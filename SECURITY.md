# Keeping each brand's data to itself

AdPilot manages many brands, often for different clients. One brand's data must never
reach another brand, and must never be sent to a model as part of a request about another
brand. Four layers make sure of that. Each one works even if the layer above it has a bug.

## 1. The database locks each brand in (row-level security)

* AdPilot's worker connects as the database owner, because it manages every brand.
* Anything that acts for **one** brand connects as that brand's own database login
  (`adpilot_brand_<profile id>`). Which logins exist is decided in `adpilot/store/isolation.py`.
* Every table that holds brand data has a Postgres row-level security policy: a brand login
  sees and writes only rows whose `profile_id` is its own. Rows with no brand (the agency's
  cross-brand chat), users, and the lock's own registry are not readable at all.
* The brand is tied to the **login**, not to a setting the session can change. A brand
  session cannot switch user, change the registry, or turn the policy off.

Turn it on once with a database user that may create roles (the Docker setup's user can, so
there it is automatic):

```bash
python -m adpilot.store.isolation setup --admin-url postgresql+psycopg://admin:...@host/adpilot
python -m adpilot.store.isolation check     # prints, per brand, which brands it can see
```

Set `ADPILOT_DB_ROLE_SECRET` to a long random value; brand logins' passwords derive from it.

## 2. Every model call goes through one door (`adpilot/ai/gateway.py`)

* A call must be for exactly one brand. "All brands" questions are answered by AdPilot's
  built-in analyst and are never sent to a model.
* Before sending, the whole request (instructions, messages, tool results) is checked for
  any other brand's name, products, SKUs, ASINs and campaign names. One match and the call
  is not sent; the built-in logic answers instead.
* The analyst's tools for that call run on the brand's locked database session, so even a
  model that asks for another brand gets "unknown brand".
* Asha sends only that brand's name and product list when reading a request.
* Every call is recorded in `ai_calls` (time, brand, purpose, model, size, sent or blocked),
  with no message content. A test fails if any code calls a model another way.

## 3. People and outside agents see one brand

* Brand viewers (Settings > Users) work inside one brand at a time, on the brand's locked
  session. Even example text on screen names only their brands.
* A Teams chat linked to a brand never gets a message that mentions another brand: such a
  message is held back and not sent.
* The MCP connector can be locked to one brand: `python -m adpilot.mcp_server --brand Voltra`
  (or `ADPILOT_MCP_BRAND`). Reads use the brand's locked session; changes and undos for
  other brands are refused.

## 4. Where the model runs

The checks above apply whatever model is used. For the strictest setups:

* **Claude in your own cloud account** (for example AWS Bedrock in the India region): data
  stays in your account.
* **Anthropic API with a zero-data-retention agreement.**
* **No model** (`ADPILOT_AI_MODE=offline`, the default): bids, budgets and alerts never
  needed one.

Also: encrypt the database disk (cloud databases do this by default), keep `.env` readable
only by its owner, and use HTTPS for the dashboard (the Docker setup does).

Tested in `tests/test_isolation.py`.
