# AgentFlow Relay Creator Manual

## What this app now includes
- Cloud-hosted Render deployment
- Public stable URL
- User onboarding endpoint
- API key generator
- Agent registration
- Workflow product creation
- Task execution ledger
- Revenue plan architecture
- SDK usage examples
- Audit logs
- Live runtime metrics

## How to start earning
1. Open `/ui`.
2. Create a workflow product for a real business pain.
3. Register your agent or webhook.
4. Run demo tasks.
5. Sell the workflow manually first.
6. Charge setup fee + monthly retainer.
7. Use `/platform/sdk` to show developer integration.
8. Add Stripe later for automatic payment collection.

## Best first paid offers
- Resume/job-search automation
- Lead generation workflow
- Customer support response workflow
- Email drafting + approval workflow
- E-commerce product monitoring workflow
- Research/report automation workflow

## Make the key vault durable
The Settings tab saves keys into the `agentflow_secrets` table of a Supabase project.
Until you set that project, saved keys live on the instance disk only and a restart, redeploy or idle spin-down loses them.

1. Create a Supabase project and run `docs/SUPABASE_SQL.sql` in its SQL editor.
2. On the Render service, set `SUPABASE_URL` to the project URL and `SUPABASE_SERVICE_ROLE_KEY` to the service role key.
3. Save a key in Settings and confirm the response says `"durable": true`.
4. Check `GET /platform/secrets` reports `"durable_store": true`.

If the durable store is not set, `POST /platform/secrets` still answers `ok` but returns `"durable": false` and a warning.
If the store is set and the write fails, it answers `ok: false` with the reason.

## Important honesty
The app contains production-style SaaS architecture in one deployable app.
Real money collection requires Stripe credentials.
Permanent database requires Supabase credentials, as described above.
Real external task execution requires connected agent credentials.
