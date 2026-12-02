from datetime import datetime
from uuid import uuid4
from cryptography.fernet import Fernet
import asyncio, base64, hashlib, os, httpx

USERS={}
AGENTS={}
WORKFLOWS={}
TASKS={}
AUDIT=[]
LOCAL_SECRETS={}

def now():
    return datetime.utcnow().isoformat()

def audit(event, data=None):
    item={"id":"aud_"+uuid4().hex[:12],"event":event,"data":data or {},"created_at":now()}
    AUDIT.append(item)
    return item

def mask(v):
    if not v:
        return None
    return v[:6]+"..." + v[-4:] if len(v) > 12 else "***"

def fkey():
    """The vault key, derived from AGENTFLOW_MASTER_SECRET so every process decrypts alike."""
    seed=os.getenv("AGENTFLOW_MASTER_SECRET","agentflow-stable-secret")
    return base64.urlsafe_b64encode(hashlib.sha256(seed.encode()).digest())

def enc(v):
    return Fernet(fkey()).encrypt(v.encode()).decode()

def dec(v):
    return Fernet(fkey()).decrypt(v.encode()).decode()

def supabase_headers(url,key):
    return {"apikey":key,"Authorization":f"Bearer {key}","Content-Type":"application/json","Prefer":"return=representation"}

async def supabase_request(method, url, key, path, json=None):
    async with httpx.AsyncClient(timeout=20) as client:
        r=await client.request(method, f"{url.rstrip('/')}/rest/v1/{path}", headers=supabase_headers(url,key), json=json)
        return {"status":r.status_code,"ok":r.status_code<300,"text":r.text}

# Durable key vault rows, defined by docs/SUPABASE_SQL.sql. The live API in
# app.main and the services layer both write through these functions, so the
# conditional write and its retry policy exist once.
SECRET_TABLE="agentflow_secrets"
SECRET_TIMEOUT=20
WRITE_ATTEMPTS=2
# The conditional pair runs twice so a row another save inserts between the two
# statements is updated instead of leaving the older value in place.
PAIR_ATTEMPTS=2
# A retry waits at least as long as the store asks; a longer wait ends the attempt.
RETRY_AFTER_BUDGET=2.0
SETTLE_READS=3
SETTLE_PAUSE=0.25
PLACEHOLDERS={"none","null","undefined","change_this","change-this-secret"}

def usable(v):
    return bool(v and str(v).strip() and str(v).strip().lower() not in PLACEHOLDERS)

def supabase_config():
    """Return the durable store address and service key, or (None, None) when unset."""
    url=(os.getenv("SUPABASE_URL") or "").strip().rstrip("/")
    key=(os.getenv("SUPABASE_SERVICE_ROLE_KEY") or "").strip()
    if usable(url) and usable(key):
        return url,key
    return None,None

def retry_after(response):
    raw=(getattr(response,"headers",None) or {}).get("retry-after")
    try:
        return max(0.0,float(raw))
    except (TypeError,ValueError):
        return None

def refusal(response):
    """Classify a failed write. Only a 4xx proves the store refused the row."""
    detail=f"{response.status_code}: {response.text[:200]}"
    if response.status_code==429:
        return "rate_limited",detail,retry_after(response)
    if 400<=response.status_code<500 and response.status_code!=408:
        return ("superseded" if response.status_code==409 else "rejected"),detail,None
    return "unknown",detail,None

async def write_once(client,url,key,row,name,stamp):
    """One conditional write, at most one row.

    A row stamped at or after ours wins, so a save that loses the race cannot
    revert the value another save stored after it.
    """
    for _ in range(PAIR_ATTEMPTS):
        try:
            updated=await client.patch(
                f"{url}/rest/v1/{SECRET_TABLE}",
                params={"name":"eq."+name,"updated_at":"lt."+stamp},
                headers={**supabase_headers(url,key),"Prefer":"return=representation"},
                json=row,
            )
            if updated.status_code>=300:
                return refusal(updated)
            if updated.json():
                return "committed",None,None
            inserted=await client.post(
                f"{url}/rest/v1/{SECRET_TABLE}",
                params={"on_conflict":"name"},
                headers={**supabase_headers(url,key),"Prefer":"return=representation,resolution=ignore-duplicates"},
                json=row,
            )
            if inserted.status_code>=300:
                return refusal(inserted)
            if inserted.json():
                return "committed",None,None
        except Exception as exc:
            return "unknown",str(exc),None
    return "superseded","the store holds a row with the same or a later timestamp",None

def read_secret_rows(timeout=None):
    """Every row of the durable table, newest first. Raises when the read fails."""
    url,key=supabase_config()
    if not url:
        raise RuntimeError("durable store is not configured")
    r=httpx.get(
        f"{url}/rest/v1/{SECRET_TABLE}",
        params={"select":"name,value_encrypted,masked_value,updated_at","order":"updated_at.desc"},
        headers=supabase_headers(url,key),
        timeout=timeout or SECRET_TIMEOUT,
    )
    if r.status_code>=300:
        raise RuntimeError(f"{r.status_code}: {r.text[:200]}")
    return r.json()

async def read_secret_row(name):
    """The stored ciphertext for one key, as (ciphertext, error)."""
    url,key=supabase_config()
    if not url:
        return None,"durable store is not configured"
    try:
        async with httpx.AsyncClient(timeout=SECRET_TIMEOUT) as client:
            r=await client.get(
                f"{url}/rest/v1/{SECRET_TABLE}",
                params={"name":"eq."+name,"select":"value_encrypted","limit":1},
                headers=supabase_headers(url,key),
            )
            if r.status_code>=300:
                return None,f"read returned {r.status_code}: {r.text[:200]}"
            rows=r.json()
    except Exception as exc:
        return None,str(exc)
    if not rows:
        return None,None
    return rows[0].get("value_encrypted"),None

async def confirm_secret_row(name,ciphertext,settle=False):
    """Read the row back. While the outcome is unconfirmed, let the store settle first."""
    reads=SETTLE_READS if settle else 1
    err=None
    for attempt in range(reads):
        stored,err=await read_secret_row(name)
        if stored==ciphertext:
            return True,None
        if err:
            return False,err
        if attempt+1<reads:
            await asyncio.sleep(SETTLE_PAUSE*(attempt+1))
    return False,err

async def save_secret_row(name,ciphertext,masked,stamp):
    """Write one key to the durable table and report what it holds: (status, error).

    status is committed, superseded (the store holds a newer row), rejected (the
    store refused the row), rate_limited (the store asked for a wait longer than
    this save allows) or unknown (the response was lost).
    """
    url,key=supabase_config()
    if not url:
        return "rejected","durable store is not configured"
    row={"name":name,"value_encrypted":ciphertext,"masked_value":masked,"updated_at":stamp}
    status,err="unknown","no write attempt completed"
    async with httpx.AsyncClient(timeout=SECRET_TIMEOUT) as client:
        for attempt in range(WRITE_ATTEMPTS):
            status,err,wait=await write_once(client,url,key,row,name,stamp)
            if status not in ("unknown","rate_limited"):
                break
            if attempt+1==WRITE_ATTEMPTS:
                break
            if status=="rate_limited":
                if wait is None or wait>RETRY_AFTER_BUDGET:
                    break
                await asyncio.sleep(wait)
    if status in ("unknown","superseded"):
        # The row itself answers both cases: a response lost after the write landed,
        # and a save whose write landed before a newer one did.
        confirmed,read_err=await confirm_secret_row(name,ciphertext,settle=status=="unknown")
        if confirmed:
            return "committed",None
        if read_err and not err:
            err=read_err
    return status,err


async def save_secret(name,value):
    LOCAL_SECRETS[name]=enc(value)
    status,err=await save_secret_row(name,LOCAL_SECRETS[name],mask(value),now())
    if status!="committed":
        return {"name":name,"masked":mask(value),"saved":False,"durable":False,"error":err}
    audit("secret_saved",{"name":name,"masked":mask(value)})
    return {"name":name,"masked":mask(value),"saved":True,"durable":True}

def get_secret_plain(name):
    v=LOCAL_SECRETS.get(name)
    if not v:
        return None
    try:
        return dec(v)
    except Exception:
        return None

def secret_status():
    return {k:{"configured":True,"masked":mask(get_secret_plain(k))} for k in LOCAL_SECRETS.keys()}
