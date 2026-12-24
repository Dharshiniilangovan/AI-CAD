# ai-cad

ai-cad is a multi-agent orchestrator platform that turns a plain-language request ("make the handle
10 mm longer") into a validated, versioned CAD model. The first use case is the mechanical design of an
electric toothbrush (no electronics or firmware). A planner picks registered agents for the
request, the orchestrator runs them, a CAD service builds the geometry and exports STEP and IGES,
six validation gates check the result, and every step is recorded in an append-only, hash-chained
audit trail and a knowledge graph. When no agent can do what is asked, the run stops with a
capability gap, and the agent factory drafts, tests and (after sign-off) publishes a new agent.

Everything runs locally: Docker Compose (FastAPI backend, React UI, Postgres with pgvector, Neo4j,
MinIO, the `cad-mcp` CAD service) plus Ollama on the host (`qwen3:8b` plans and drafts, `qwen3:4b`
runs the agents, `nomic-embed-text` embeds).

### Requirements map

| Requirement | Where it is implemented |
| --- | --- |
| Planner and router | `backend/app/services/planner_service.py`; `POST /api/v1/plans`; "Planner/Router" below |
| Agent factory with duplicate detection | `agent_factory_service.py`: embedding similarity (0.80 duplicate, 0.60 to 0.80 judge model), then draft; `POST /api/v1/agent-factory/requests`; "Agent Factory" |
| Auto-test | the factory runs each draft on qwen3:4b against its own validation case before sign-off (`test_failed` blocks publishing); `POST /api/v1/agents/{id}/versions/{v}/test-result` |
| Provenance and sign-off | `provenance` on every factory-made agent version (gap, model, prompt doc, duplicate check, test, approver); `/approve` and `/reject`; `agent_factory_require_signoff: true` |
| STEP and IGES output | `cad_mcp/export.py` (CadQuery/OpenCascade), round-trip volume check; `GET /api/v1/artifacts/{id}/download`; in-browser 3D view of the STEP solid ("3D viewer") |
| Six validation gates, each logged with rule and measured value | `backend/app/validation/` (geometric validity, assembly fit, ergonomics, DFM, IPX7 sealing, regression); one `validation_results` row per rule with `measured_value`, `threshold`, `message`; "Validation and guardrails" |
| MinIO artifact store | `backend/app/storage.py`, `cad_mcp/storage.py`; bucket `cad-artifacts`; `artifacts` table with sha256 |
| Versioned Markdown context | `markdown_service.py`; `/api/v1/context/docs` (versions, diff, rollback); prompts and agent instructions are pinned doc versions |
| Guardrails | `guardrail_service.py` and `POST /api/v1/guardrails/check-spec` (rule limits before any build, from `config/rules.yaml`); prompt cleaning; only published agent versions run, each only the build tool its manifest names and its bound MCP server declares; factory-made agents are spec-only |
| Append-only audit trail | `audit_service.py`, table `audit_events` (hash chain; a database trigger refuses UPDATE and DELETE); `GET /api/v1/audit/events`, `GET /api/v1/audit/verify` |
| Knowledge graph | `backend/app/graph/` and `graph_service.py` (Neo4j: Design, Feature, Parameter, ValidationResult, Artifact, AgentRun); `/api/v1/graph/*`; rebuilt from Postgres with `POST /api/v1/graph/rebuild` |

## Prerequisites

- Docker with Compose v2
- [Ollama](https://ollama.com) running **on the host** (it is not part of the Compose stack):

  ```sh
  ollama pull qwen3:8b
  ollama pull qwen3:4b
  ollama pull nomic-embed-text
  ```

  The backend reaches it at `http://host.docker.internal:11434`. If Ollama is not running, the
  stack still works; `/health` reports Ollama as down.

## Run

```sh
cp .env.example .env   # already done if you cloned a prepared checkout
make up                # docker compose up -d --build
make logs              # follow logs
make down              # stop (volumes are kept)
```

| Service       | URL / port                                   |
| ------------- | -------------------------------------------- |
| Backend       | http://localhost:8000 (`/health`, `/docs`)   |
| Frontend      | http://localhost:5173                        |
| Neo4j browser | http://localhost:7474 (neo4j / aicad-graph-123) |
| Neo4j bolt    | localhost:7687                               |
| MinIO console | http://localhost:9001 (aicad / aicad-secret-123) |
| MinIO API     | http://localhost:9000                        |
| cad-mcp       | http://localhost:8001 (`/health`, MCP at `/mcp`) |
| Postgres      | localhost:5432 (aicad / aicad, db `aicad`)   |

MinIO, Inc. no longer publishes its community images upstream, so the stack uses the community
fork image `pgsty/minio` (same S3 API and `MINIO_ROOT_USER` / `MINIO_ROOT_PASSWORD` env vars).
There is no init job: the backend creates the `cad-artifacts` bucket on startup (retrying for up
to 30 seconds while MinIO comes up) and `/health` re-checks it.

```sh
curl -s localhost:8000/health
docker compose exec backend alembic current       # -> 0009 (head)
docker compose exec postgres psql -U aicad -d aicad -c "\dx"   # lists "vector"
```

## Production (local)

`docker-compose.prod.yml` runs the same services as their built images: no source mounts, no
`--reload`, the UI as a static build served by nginx with `/api` proxied to the backend, health
checks on every service, `restart: unless-stopped`, named volumes (`ai-cad-prod_*`), and database
ports on 127.0.0.1 only. It uses its own Compose project (`ai-cad-prod`) and ports, so it can run next
to the dev stack.

```sh
make pull-models                               # on the host: qwen3:8b, qwen3:4b, nomic-embed-text
cp .env.production.example .env.production     # git-ignored; set every CHANGE_ME
openssl rand -hex 24                           # a URL-safe password; use one per service
make prod-up                                   # build, start, wait until every service is healthy
make prod-logs                                 # follow logs
make prod-down                                 # stop (volumes are kept)
```

`make prod-up PROD_ENV=<file>` uses another env file. The `preflight` service checks the
credentials first. Nothing else starts while a password is missing, is still `CHANGE_ME`, or is a
dev default (`aicad`, `aicad-graph-123`, `aicad-secret-123`). The output is then:

```text
preflight: REFUSING TO START: POSTGRES_PASSWORD is the dev default or the placeholder
preflight: REFUSING TO START: NEO4J_PASSWORD is the dev default or the placeholder
preflight: REFUSING TO START: MINIO_ROOT_PASSWORD is the dev default or the placeholder
```

On every start, the backend runs `alembic upgrade head` and then the idempotent seed
(`python -m app.seed`). If the seed fails (for example because Ollama is down), the API starts
anyway and the next start tries the seed again. The seed is not run on dev start; there, run it
once with `docker compose exec backend python -m app.seed`.

| Production service | Port |
| --- | --- |
| UI and API (nginx; `/api/...`, `/health` is not exposed) | http://localhost:8080 (`PROD_HTTP_PORT`) |
| Postgres | 127.0.0.1:5433 |
| Neo4j browser / bolt | 127.0.0.1:7475 / 127.0.0.1:7688 |
| MinIO API / console | 127.0.0.1:9002 / 127.0.0.1:9003 |
| backend, cad-mcp | not published (Compose network only) |

When nginx cannot reach the backend, it answers `502` with `x-backend-unreachable: 1`, the same as
the dev server, so the UI shows its "Backend unreachable" banner.

## Backup and restore

```sh
make backup                                    # dev stack; STACK=prod for the production stack
make restore BACKUP=backups/<timestamp>        # asks you to type the stack name; YES=1 skips that
```

A backup is a folder `backups/<UTC timestamp>/` (git-ignored) with:

- `postgres.dump`, from `pg_dump -Fc` (compressed);
- `minio.tar.gz`, the MinIO data volume;
- `manifest.json`, with the audit verify result, the event count, the alembic revision, and the
  design, version, artifact, agent and run counts.

Neo4j is not backed up: the graph is derived data and is rebuilt from Postgres.

The restore runs these steps in order:

1. It checks the backup (`pg_restore --list`, `tar -tzf`, `manifest.json` with an intact audit
   chain) and stops if any check fails.
2. It takes a safety backup of the current state into `backups/pre-restore-<timestamp>/` and
   checks it the same way.
3. It stops the backend and cad-mcp, drops and recreates the database, and runs `pg_restore`.
4. It replaces the MinIO volume, empties Neo4j, and starts the services again.
5. It checks that the audit chain verifies with exactly the event count recorded in the backup.
6. It rebuilds the graph for every design version (`POST /api/v1/graph/rebuild`). Each rebuild
   appends one `graph.design.built` event, and it checks the chain again (backup count plus one
   per version).

To rebuild one version by hand: `curl -X POST 'localhost:8000/api/v1/graph/rebuild?design_id=<id>&version=<n>'`.

## CAD service (`cad-mcp`)

Builds a parametric toothbrush with CadQuery, measures it and stores STEP + IGES in MinIO. Its
five MCP tools are served over streamable HTTP. Tools, spec, metrics and known simplifications:
[cad_mcp/README.md](cad_mcp/README.md).

Every export becomes a numbered design version in Postgres, with its STEP/IGES files registered as
artifacts (the `artifact_id` is part of the MinIO key):

| Endpoint | |
| --- | --- |
| `POST /api/v1/designs/ingest` | register an export (cad-mcp calls this; 201, or 200 if replayed) |
| `GET /api/v1/designs`, `/designs/{id}`, `/designs/{id}/versions`, `/designs/{id}/versions/{n}` | list and inspect |
| `GET /api/v1/artifacts/{artifact_id}`, `/artifacts/{artifact_id}/download` | metadata, and the file streamed from MinIO |

`X-Actor` and `X-Actor-Type` (`user`, `agent`, `system` or `policy`) set who the audit events name.

```sh
curl -s localhost:8001/health
docker compose exec cad-mcp python -m cad_mcp.demo list-tools
docker compose exec cad-mcp python -m cad_mcp.demo export-default
docker compose exec cad-mcp pytest -q
```

## Validation and guardrails

`POST /api/v1/designs/{id}/versions/{n}/validate` runs six gates, in this order, on the stored data of
a version. It is deterministic, and nothing triggers it automatically. Every call stores a new run and
writes `validation.run.started`, one `validation.rule.evaluated` per rule (rule, measured value,
threshold) and `validation.run.completed` to the audit trail. The results also go into the graph.

| Gate | Rule id | `config/rules.yaml` key | Default limit |
| --- | --- | --- | --- |
| 1 geometric_validity | `geometric_validity.brep_valid` | – | every part valid |
| | `geometric_validity.solids_per_part` | – | 1 |
| | `geometric_validity.step_solids`, `.iges_solids` | – | one per part (3) |
| | `geometric_validity.step_volume_error`, `.iges_volume_error` | `roundtrip_volume_error_max_percent` | max 0.5 % |
| 2 dfm | `dfm.min_wall_thickness` | `wall_thickness_min_mm` | min 1.0 mm |
| | `dfm.min_draft_angle` | `draft_angle_min_deg` | min 1.0 deg |
| 3 ergonomics | `ergonomics.handle_diameter` | `handle_diameter_mm` | 20 to 35 mm |
| | `ergonomics.handle_length` | `handle_length_mm` | 120 to 200 mm |
| 4 assembly_fit | `assembly_fit.coupling_clearance` | `coupling_clearance_mm` | 0.1 to 0.3 mm (diametral) |
| | `assembly_fit.cavity_margin` | `cavity_margin_min_percent` | min 10 % |
| | `assembly_fit.cavity_inside_body` | – | true |
| 5 sealing_ipx7 | `sealing_ipx7.groove_present.<boundary>` | – | true |
| | `sealing_ipx7.oring_squeeze.<boundary>` | `oring_squeeze_percent` | 10 to 30 % (assumption) |
| | `sealing_ipx7.groove_fill.<boundary>` | `oring_groove_fill_max_percent` | max 85 % (assumption) |
| 6 regression | `regression.max_deviation` | `regression_deviation_threshold_percent` | max 20 % (above it: fail) |

`<boundary>` is `end_cap_joint` or `coupling_shaft`, so a full run has 20 results.

- **Status:** a limit is inclusive. A measurement missing from the stored data is a `flag`, never a
  pass. A run is `failed` with any `fail`, else `passed_with_flags` with any `flag`, else `passed`.
- **Halting:** a failure in gate 1 always skips the later gates. With `{"halt_on_fail": true}` a
  failure in any gate does. Skipped gates are in `gates_not_run`.
- **Squeeze** counts the joint clearance: `(ring - gap) / ring`, gap = groove depth + clearance / 2.
  The squeeze with the parts pushed fully off-centre (6.7 % by default) is in `details`, not gated.
- **Regression** compares with the latest earlier version whose most recent run was accepted. A
  deviation over the threshold fails unless the body has
  `{"regression_override": {"reason": "...", "approved_by": "..."}}`; then it is a `flag`. There is no
  authentication yet, so `approved_by` is only a name.
- **Rules:** edits to `config/rules.yaml` apply without a restart. `GET /api/v1/rules` shows the rules
  in force and the file's sha256. A broken file gives a 503 until it is fixed.

`POST /api/v1/guardrails/check-spec` with `{"spec": {...}}` checks wall thickness, draft angle, handle
diameter, handle length and coupling clearance on a spec before anything is built, with the gates' own
limits. A missing field is a violation. Nothing calls it automatically yet.

Other reads: `GET /api/v1/designs/{id}/versions/{n}/validations` and
`GET /api/v1/validation-runs/{run_id}`.

**Known gaps.** "Passed" does not cover these, because the stored data cannot show them:

- Undercuts. cad-mcp lists only the O-ring grooves it cut itself; finding others needs an analysis of
  the faces against the mould pull direction.
- Self-intersections beyond OpenCascade's standard validity check.
- Walls outside the handle shell (for example around the brush-head socket), and draft outside the
  handle cone.
- O-ring stretch, inner diameter and material.
- Real IPX7 protection. Gate 5 is a geometric proxy; IPX7 needs a physical immersion test.

## Planner/Router

`POST /api/v1/plans` with `{"prompt": "...", "design_id": null, "version": null}` decides which
registered agents a design request needs, in what order, and what no agent can do. It runs nothing and
creates no agents. A call takes about 15 to 40 s on qwen3:8b.

1. Read the active version of the Markdown doc `planner_system_prompt` and, if `design_id` is given, the
   features of that version (default: the latest) from Neo4j, or from Postgres if the graph cannot answer.
2. Shortlist the published agents closest to the request (`PLANNER_CANDIDATES_K`, default 10), each at
   its highest published version.
3. One call to the planner model with the shortlisted manifests. A reply that breaks the schema or the
   checks below goes back with the errors, at most twice (three attempts in all, one `llm.call` event).
   The call runs with thinking off, a 12,288-token context (`PLANNER_NUM_CTX`; Ollama's default 4,096
   cuts the prompt) and a 180 s read timeout per attempt (`PLANNER_TIMEOUT_SECONDS`).
4. Compare each reported gap with all published agents, store the plan, write the audit events.

**The model chooses; the code only checks.** There is no routing table and no default plan:

- every step uses a shortlisted agent at its published version, and each agent at most once;
- `depends_on` names earlier steps only, so there are no cycles;
- every candidate is either a step or in `skipped_agents` with a reason;
- `requirements` agrees with the steps and gaps, so an unmet need cannot disappear;
- a plan without steps needs a confirmed gap.

| Plan field | Meaning |
| --- | --- |
| `request`, `design_context` | the request, and the design summary exactly as the model saw it |
| `status` | `needs_agents` with at least one confirmed gap, else `ready` |
| `requirements` | the model's analysis: each need, the agent that covers it (or null), why |
| `steps` | `step_id`, `agent_name`, `agent_version`, `purpose`, `depends_on`, `reason` |
| `parallel_groups` | step ids that can run together, in order; derived from `depends_on` |
| `skipped_agents` | `agent_name`, `reason` |
| `gaps` | `gap_id`, `capability`, `required_inputs`, `required_outputs`, `tools_needed`, `reason`, `closest_existing`, `verdict` |
| `notes`, `requires_validation` | remarks and warnings; always `true` |

**Gaps.** Each reported gap is compared with every published agent, using the gap written like a
manifest (capability, inputs, outputs, tools). A best similarity at or above
`planner_gap_similarity_threshold` in `config/rules.yaml` (0.73) labels it `likely_covered`, below it
`confirmed`. The label is a backstop, not the decision (see known limits). A gap that looks covered is
sent back to the model; if it insists, the gap stays as `likely_covered` with a warning in `notes`.

**Errors.** 422 bad input (the prompt is 1 to 4,000 characters), 404 unknown design or version, 502 no
valid plan after three attempts, 503 Ollama unreachable or too slow. The last two write
`planner.plan.failed`, mark the run `failed` and store no plan. After a successful plan the run stays
`pending`, so whoever executes the plan can continue the same trace.

**Audit.** `planner.plan.requested`, with `planner.candidates.retrieved`, `llm.call` and
`planner.plan.created` or `planner.plan.failed` below it. The reasoning on `planner.plan.created` is the
model's `requirements` analysis: the planner runs with thinking off, which was 4 to 5 times faster on
full designs and more accurate.

**Editing the prompt.** The seed creates version 1 from `backend/app/prompts/planner_system_prompt.md`
and never touches the doc again, so later edits to that file only affect new databases. To change the
prompt, add a version; it applies to the next plan, and `rollback` undoes it.

```sh
curl -s localhost:8000/api/v1/context/docs                                   # find the doc id
curl -s -X POST localhost:8000/api/v1/context/docs/<id>/versions \
  -H 'Content-Type: application/json' -d '{"content": "...", "message": "why"}'
curl -s -X POST localhost:8000/api/v1/context/docs/<id>/rollback \
  -H 'Content-Type: application/json' -d '{"to_version": 1}'
```

Other reads: `GET /api/v1/plans/{plan_id}` and `GET /api/v1/plans?limit=&design_id=` (newest first).

**Seed upgrades.** The planner only knows what manifests declare. `python -m app.seed` creates the six
agents with their current manifests on a fresh database. On an existing one it upgrades an agent only
if its newest version is the published seed version and still carries a manifest an earlier seed
shipped (`previous_manifests` in `app/seed.py`); anything a user changed is left alone. The upgrade
goes through the registry lifecycle and its audit events: new version (embedded), test result,
testing, published, then the superseded version is deprecated. If the embedding service is down,
nothing changes and the next run tries again. So far this applies to `ergonomics_handle_agent`, whose
first manifest left out the shell's `wall_thickness_mm` and `draft_angle_deg` that `build_handle`
takes.

**Known limits.**

- The model is not deterministic. The checks guarantee a well-formed plan, not the best one.
- A single similarity threshold does not cleanly separate real gaps from covered capabilities.
  Measured on 2026-12-22 with nomic-embed-text, ten of each, written like manifests: real gaps 0.556
  to 0.702, covered capabilities 0.693 to 0.912, so the two ranges overlap between 0.693 and 0.702
  (a draft-angle change for the handle scores 0.693, a travel case 0.702). 0.73 is kept as a backstop
  only: the LLM planner is the primary decision-maker, and gap verification only labels a gap
  `likely_covered` or `confirmed`. A covered capability that the model words as a gap can therefore
  come out `confirmed` and make the plan `needs_agents`.
- A precise duplicate-capability check belongs to the Agent Factory (below): embedding similarity plus
  an explicit judge plus human sign-off before a new agent is created.
- Thresholds must be measured again whenever agents are added or their manifests change.
- Measured with prompt version 1 on an Apple M5 (16 GB), after the handle manifest was corrected: 18 of
  18 real-model runs passed their structural checks on the first attempt (wall thickness with and
  without a design, handle resize, full design, UV-C gap, and two probes for false gaps: a draft-angle
  change and "thicker walls"), at 15 to 37 s per plan. None reported covered work as a gap.
- The handle agent's own instructions (its prompt document) still mention only length and grip
  diameter, although its manifest now declares wall thickness and draft angle. They are placeholder
  text, to be reviewed when agent execution is built.
- With many more than 10 published agents, one search over the whole request may miss one it needs.

## Agent Factory

When the planner reports a gap that no agent covers, `POST /api/v1/agent-factory/requests` can draft a
new agent for it. The factory tests the draft with the local models and publishes it with its
provenance, by default only after a person signs off. It goes through the same registry calls and
publish gate as everyone else, and every step is audited. It does not run agents (there is no runtime
orchestrator yet), and it never creates a tool, skill or MCP server.

```sh
# from a planner gap (once per plan and gap), or from a raw gap with the same fields
curl -s -X POST localhost:8000/api/v1/agent-factory/requests -H 'Content-Type: application/json' \
  -H 'X-Actor: operator' -d '{"plan_id": "<plan id>", "gap_id": "g1"}'
curl -s -X POST localhost:8000/api/v1/agent-factory/requests/<id>/approve \
  -H 'Content-Type: application/json' -d '{"approved_by": "operator", "note": "ok"}'
curl -s -X POST localhost:8000/api/v1/agent-factory/requests/<id>/reject \
  -H 'Content-Type: application/json' -d '{"rejected_by": "operator", "reason": "out of scope"}'
curl -s 'localhost:8000/api/v1/agent-factory/requests?status=awaiting_signoff'   # also GET .../{id}
```

A request runs synchronously. In acceptance it took 48 to 59 s when it drafted an agent (judge 6 to
8 s, draft on qwen3:8b 36 to 46 s, auto-test on qwen3:4b about 4 s), and 10 s to find a duplicate.

| Status | Meaning | Agent version |
| --- | --- | --- |
| `duplicate_found` | an existing agent already delivers it; nothing was created | none |
| `needs_tool` | the model says the outputs cannot be specified without a tool that does not exist | none |
| `test_failed` | the auto-test failed; approval is refused by the publish gate; can be rejected | testing |
| `awaiting_signoff` | the auto-test passed; waits for `/approve` or `/reject` | testing |
| `published` | approved, or auto-approved under the policy below | published |
| `rejected` | refused at sign-off; the version is retired and stays in the history | deprecated |
| `failed` | the model gave no valid draft, or Ollama or the embedding service failed | as far as it got |

**1. Duplicate check.** The gap, written like a manifest, is compared with every agent's best
non-deprecated version: published, and also draft and testing (so a second request for the same gap
finds the first one's agent). With `agent_factory_duplicate_similarity` (0.80) and
`agent_factory_judge_min_similarity` (0.60) in `config/rules.yaml`:

- 0.80 or more: duplicate; no model call.
- 0.60 to 0.80: a judge call on qwen3:8b with the top 3 manifests (prompt doc
  `agent_factory_duplicate_judge_prompt`) decides. It must name one of those three agents.
- below 0.60: new.

Embedding similarity alone cannot decide: on 2026-12-22 (nomic-embed-text, six seeded agents),
capabilities the seeded agents already cover scored 0.693 to 0.912 and real gaps 0.566 to 0.702. The
judge was correct on 13 of 13 probes in the band. In acceptance it confirmed "adjust the handle wall
thickness and grip diameter" (0.772) as `ergonomics_handle_agent` and cleared the UV-C chamber
(0.647), the charging coil pocket (0.606) and the travel cap (0.682) as new.

**2. Draft.** One qwen3:8b call (prompt doc `agent_factory_system_prompt`) gets the gap, the published
skills it may bind, the MCP servers and tools that exist (listed so it knows them, never to bind), and
every agent's name. It writes the name, manifest, bindings, instructions in Markdown, a validation
case, and the tools it would need but that do not exist. An invalid draft goes back to the model with
the errors (three attempts in all). A draft is invalid if:

- it binds an MCP server or a tool, or its `manifest.tools` is not empty: factory agents are never
  tool-bound; a tool the agent would need goes to `missing_tools`;
- it binds a skill that is not published, lists a skill it did not bind, or names in `missing_tools`
  a tool the registry already has;
- its outputs and inputs do not include the gap's `required_outputs` and `required_inputs` by exact
  name, or its fields are not unique snake_case names;
- its name is taken (deprecated agents included), looks like an edition (`v2`, `new`, `2`), or
  contains or is contained in the base name of an agent that still has a version that is not
  deprecated (a rejected or retired agent's name may be contained in a new one);
- its manifest is identical to an existing one;
- its validation case does not give a value for every declared input.

Factory agents deliver parameter specifications (numbers in mm and degrees, lists, objects), not
geometry. A missing build tool is recorded under `missing_tools` in the provenance as a follow-up; it
does not stop the request. A draft that passes is created through the registry as v1 (manifest
embedded, instructions pinned as the Markdown doc `agent/<name>/prompt`) and moved to `testing`. A
draft manifest 0.80 or more similar to an existing one is only a warning in `provenance.warnings`.

**3. Auto-test.** qwen3:4b runs the agent's own instructions on its validation case, with Ollama
constrained to a schema of the declared outputs. Each output field is checked for presence, JSON type
and non-emptiness. Up to three attempts; every attempt's output and checks are kept. The result goes
through `record_test_result`, with the case, raw output, checks, model and latency under `details`.
This proves the agent returns its declared contract for one realistic case. It does not prove the
values are good engineering: that is what sign-off and the validation gates are for.

**4. Sign-off.** With `agent_factory_require_signoff: true` (the default), a passing agent waits in
`testing`. `/approve` publishes it through the normal gate and records the approver in the provenance.
`/reject` records who and why, then retires the version (testing to deprecated, the only transition the
factory adds, audited as `agent.version.transition`). With `false`, a passing agent is published at
once; the provenance and the `factory.agent.auto_approved` event name the policy. Either way, a failed
or missing test blocks publishing, and a version that has not been published is never a planner
candidate.

**Provenance** on the version: origin and creator `agent-factory`, who requested it, plan and gap, the
gap's reason and spec, the drafting model and prompt doc version, the duplicate check, missing tools,
the validation case, the test summary, and the sign-off. Keys are only ever added.

**Idempotency.** One request per plan and gap: asking again returns the existing request (200). A
`failed` request resumes in place: from the auto-test if its agent version is still unreleased, else
from the start. A request that fails after its draft version exists retires that version
(`agent_service.retire_unreleased`, audited, with the failure as the reason), so later requests for
the gap do not find it as a duplicate. `/reject` also accepts a `failed` request whose version was
never released (older data). In the auto-test, an Ollama HTTP error or read timeout uses up one of
the three attempts; only Ollama being unreachable (connection refused or connect timeout) ends the
request with 503.

**Audit.** In the request's run (`agent factory: <capability>`), in order: `factory.request.created`,
`llm.call` (judge), `factory.duplicate.checked`, `llm.call` (draft), the registry's own events
(`agent.created`, the prompt doc, `agent.version.created`, `agent.version.transition`),
`factory.draft.generated`,
`llm.call` (test), `agent.version.test_result`, `factory.test.completed`,
`agent.version.provenance_added`, then `factory.signoff.requested` and later `factory.agent.approved`
or `factory.agent.rejected` (or `factory.agent.auto_approved`); `factory.request.needs_tool` and
`factory.request.failed` end a request early. A refused approval is recorded as `blocked`. No database
transaction stays open during a model call, so the audit chain is never locked while a model runs.

**Errors.** 422 bad body (`plan_id` and `gap_id` together, or `gap`, not both), 404 unknown plan or gap
or request, 409 approve or reject in the wrong state (or the publish gate refused), 502 no valid draft
after three attempts, 503 Ollama or the embedding service unreachable, or the prompt docs missing (run
`python -m app.seed`).

**Known limits.**

- The judge, the draft and the `needs_tool` decision come from a model and can vary between runs. The
  code checks the structure; the person signing off checks the content.
- The auto-test checks the contract (fields, types, non-empty), not whether the numbers are right.
- Factory agents produce parameter specifications only. Geometry needs a new cad-mcp tool, which is
  out of scope here and recorded as a follow-up. The runtime orchestrator runs every factory agent
  spec-only as well, whatever its manifest says (`travel_cap_ventilation_agent` v1, published before
  the no-tools check with four build tools, is deprecated; an optional `reason` on
  `POST /api/v1/agents/{id}/versions/{v}/transition` is kept in the audit event).
- The prompt doc `agent_factory_system_prompt` is at v2: a gap whose `tools_needed` names a build tool
  is drafted as a spec agent with the tool in `missing_tools`; `needs_tool` is only for outputs that
  cannot be expressed as parameters at all. `python -m app.seed` adds v2 to a database that still has
  the unedited seeded v1 (kept in `app/prompts/previous/`), with an audited `markdown.version.added`;
  an edited or rolled-back doc is left alone.
- The identical-manifest check includes deprecated versions: a redraft that repeats a rejected
  agent's manifest exactly is refused.
- The thresholds were measured with six agents. Measure again whenever agents are added or their
  manifests change: every new agent moves the score distribution.
- An agent that the factory published can be the only step of a later plan, as in the third UV-C
  re-plan in acceptance: the planner decides which of the other agents to include.

## Runtime orchestrator

`POST /api/v1/orchestrator/runs` takes a prompt from plan to validated design version: it plans the
request, runs the planned agents, builds and stores a new version, validates it and updates the
knowledge graph, with every step in the audit trail. It answers 202 at once; one worker thread in the
backend runs the runs one at a time (Ollama serialises model calls anyway).

```sh
curl -s -X POST localhost:8000/api/v1/orchestrator/runs -H 'Content-Type: application/json' \
  -H 'X-Actor: operator' -d '{"prompt": "Make the handle 10 mm longer", "design_id": "<id>"}'
curl -s localhost:8000/api/v1/orchestrator/runs/<run_id>          # status, steps, version, validation
curl -s localhost:8000/api/v1/runs/<run_id>/trace                 # every audit event, nested
curl -s 'localhost:8000/api/v1/orchestrator/runs?status=failed&limit=20'
curl -s -X POST localhost:8000/api/v1/orchestrator/runs/<run_id>/resume
```

Body: `prompt` (1 to 4,000 characters), optional `design_id` and `design_version` (default: the latest
version), optional `idempotency_key` (the same key returns the same run with 200; the same key with a
different request is a 409). 404 for an unknown design or version, 422 for a bad body. The run id is
the audit run id, so `/api/v1/runs/{id}` and its trace work as for any run.

**Flow.**

1. **Planning:** `planner_service.create_plan` under the run. A plan with a confirmed gap
   (`needs_agents`) ends the run `blocked`: nothing runs and no agent is created; `outcome.hint` gives
   the agent-factory request for each gap.
2. **Executing:** the plan's parallel groups in order, the steps of a group one after the other. Each
   step runs the agent at exactly the version the plan pinned (a step fails if that version is no
   longer published) and is ONE worker-model call (qwen3:4b, thinking off, 8,192-token context, 180 s
   per attempt): the agent's own instructions as the system prompt; the request, its step, the current
   design parameters, the rule limits in force, earlier measurements and the outputs of the steps it
   depends on as the user message. The reply is held to a JSON schema: every manifest output that is
   not a `cad_ref`, plus, for a tool agent, `tool_arguments`, the complete spec sections its cad-mcp
   tool takes, typed from cad-mcp's live `tools/list` schema. Invalid replies go back with the errors,
   three attempts in all; then the step fails and says why.
   **Consistency check (tool agents):** a reported value must equal the value sent to the tool. For
   each reported output object, the ONE `tool_arguments` section sharing the most field names with it
   (read from the live tool schema and the reply; no per-agent map) is compared on the shared fields
   only, so computed values (`cavity_diameter_mm`, `expected_margin_percent`, ...) are never compared.
   A mismatch ("'handle_parameters.length_mm' reports 180 but 'tool_arguments.handle.length_mm' sends
   170") is an invalid attempt like any other. A tie between sections, or no shared field, skips the
   comparison and records `consistency_check_skipped` in the step's `warnings`.
3. **Tool call:** for a tool agent (bound to a declared cad-mcp tool other than `export_step_iges`),
   the orchestrator calls that tool once, deterministically, with the agent's sections. The model
   never calls tools. An infeasible-geometry or transport error fails the step with cad-mcp's
   message; there is no hidden correction by the model. The dfm and validation agents (their only
   tool is `export_step_iges`) and factory agents are spec-only: their output stays on the step and is
   never merged or exported.
4. **Merge:** each tool step's sections replace those of the spec, in order. Every change is recorded
   per step and for the run as `{path, from, to}`; if two steps change the same field, the later one
   wins, visibly. A tool step that changes nothing on an existing design is not retried or failed:
   it gets the warning `no_effective_change` (in the step's `warnings` and in `outcome.warnings`).
5. **Export:** if anything changed (or there is no base design and a tool step ran),
   `export_step_iges(spec, design_id, parent_version, run_id)`: cad-mcp writes STEP and IGES to MinIO
   and registers a NEW version through `POST /designs/ingest`, which also starts the graph build. An
   existing version is never changed. Without `design_id` the run starts from cad-mcp's own defaults
   (read from the export tool's schema) and the export creates a new design. Nothing changed on an
   existing version: no export, no validation, the run ends `succeeded`.
6. **Validating:** the six gates (20 rules), then the graph build with the results.

The first failed step stops the run; the rest are recorded `skipped`. No database transaction is
open during a model or tool call: every state change is committed before one starts.

**Statuses.** `orchestrator_runs.status`, with the shared `runs.status` it maps to:

| Status | Meaning | `runs.status` |
| --- | --- | --- |
| `pending` | queued | pending |
| `planning`, `executing`, `validating` | in progress | running |
| `succeeded` | done; validation passed, or nothing to build | succeeded |
| `succeeded_with_flags` | done; validation passed with flags | succeeded |
| `failed_validation` | a gate failed; the version stays stored; `error` holds the rule messages | failed |
| `blocked` | the plan needs agents nobody has | blocked |
| `failed` | planning, a step, the export or a restart stopped it; `error` says which | failed |

`GET /api/v1/orchestrator/runs/{id}` shows the plan (steps, groups, gaps), every step (kind, tool,
output, spec changes, tool result, model attempts and latencies, error), the new version and its
artifacts, the validation run with its failed and flagged rules, the graph result, the error and the
hint. A graph failure does not change the run status; it is in `outcome.graph`
(`POST /api/v1/graph/rebuild` recovers).

**Regression threshold.** `regression_deviation_threshold_percent` is 20: the largest change of a key
metric (total volume, minimum wall, cavity margin, head angle) against the newest earlier version of
the design whose latest validation passed. Up to 20 % the rule passes, so a normal run ends
`succeeded`; above it the rule fails and the run ends `failed_validation` (the version is kept). Measured
on demo1: handle 150 -> 160 mm moves the volume 8.5 %, wall 1.9 -> 2.2 mm moves the minimum wall
15.8 % (both pass), wall 1.9 -> 0.8 mm moves it 57.9 % (fails, next to the DFM rule). A version with no
validated predecessor passes ("becomes the baseline"). With the threshold set to `null` the rule only
flags, and runs end `succeeded_with_flags`.

**Restart safety.** The queue lives in memory, and `uvicorn --reload` restarts the backend whenever a
backend file is saved. Each process has a boot id; at startup every unfinished run of another boot is
marked `failed` with "interrupted by a backend restart during <phase> (step sN)" and a
`run.interrupted` event, and its audit run is closed. Nothing is deleted.
`POST .../runs/{id}/resume` continues a failed run as a NEW linked run (`resumed_from_run_id`): it
reuses the plan and the succeeded steps (`reused_from_step_id`; they are not re-run), and a version
the old run already exported and its validation run, instead of exporting again; it runs the rest.
Resuming the same run again returns that resumed run (200).

**Audit.** Under the run: `run.created`, `run.planning`, the planner's `plan.*`, then per step
`run.step.started` with its `llm.call`, `mcp.tool.call` and `run.step.completed` (or
`run.step.failed`) nested under it, `run.step.skipped`, then `mcp.tool.call` (export), ingest's
`design.*`, `run.version.created`, `validation.*`, `graph.*`, `run.graph.updated`,
`run.validation.completed`, `run.blocked`, `run.completed` (with the orchestration status) and
`run.finished`; `run.interrupted` and `run.resumed` when they apply.

**Agent instructions.** The six seeded agents' instructions are in `backend/app/prompts/agents/`:
inputs and how they map to the spec, units, the rule limits as of now (the limits in each step message
take precedence), the exact reply keys, and never clamp a requested value (report it; the gates
decide). `python -m app.seed` publishes them over the earlier placeholder texts through the registry
lifecycle (new version, test result "seed upgrade of seeded instructions, no real test yet", testing,
published, old version deprecated), only for an agent whose newest version is the unedited seed.

**Known limits.**

- One prompt, one plan, one pass. There is no retry loop after a failed gate; a person changes the
  prompt and runs again.
- Tool agents echo the complete sections of their tool. The diff makes any value the model changed
  without being asked visible, but nothing removes it.
- Only `tool_arguments` reach the geometry. The consistency check catches a model that reports one
  value and sends another; a model that leaves the value unchanged in both places is not caught, and
  the step only gets `no_effective_change` (the run ends `succeeded` with no new version).
- The orchestrator's real-model tests (`tests/test_orchestrator_real.py`) drive the live backend and
  start from demo1 v4; each run adds a version to demo1 in the dev database.
- Spec-only agents' outputs (DFM findings, validation report, factory agents' specs) are stored, not
  acted on: the deterministic gates decide.
- The auto-test of seeded instructions is not a real test (see the note above); the real-model runs
  are the evidence so far.
- Parallel groups run one step at a time; with one worker thread, runs queue behind each other.
- A restart interrupts runs; resuming is a manual call.

## Frontend

A React UI over the existing API: submit a prompt, watch the run live, and browse designs and
their validation. React 18, Vite, TypeScript (strict), Tailwind CSS v4, TanStack Query and React
Router 6. Agents, factory sign-off, audit and graph pages, 3D views and auth are out of scope; those
stay API-only.

```sh
docker compose up -d frontend                    # dev server on http://localhost:5173
docker compose exec frontend npm install         # after package.json changes (node_modules is a container volume)
docker compose exec frontend npm test            # unit tests (Vitest, React Testing Library, mocked fetch)
docker compose exec frontend npx tsc --noEmit    # type-check
docker compose exec frontend npm run build       # type-check + production build into frontend/dist
```

Node.js is not needed on the host: every command runs in the `frontend` container.

**API access.** The browser only talks to the dev server. Vite forwards `/api` to
`http://backend:8000` on the compose network (`API_PROXY_TARGET` overrides it). When the backend
cannot be reached, the proxy answers `502` with `x-backend-unreachable: 1`, and the UI shows a
"Backend unreachable" banner; it keeps polling and clears the banner by itself once the backend
answers again. Writes send `X-Actor: web-ui`, so the audit trail shows them as coming from the UI.
(`VITE_API_URL` in `docker-compose.yml` is no longer used.)

**Routes**

| Route | What it shows | Endpoints |
|-------|---------------|-----------|
| `/` | redirects to `/runs` | |
| `/runs` | Run form (prompt; optional base design and version, default "No base design") and the latest 50 runs with a status filter, refreshed every 5 s | `GET /designs`, `GET /designs/{id}/versions`, `POST /orchestrator/runs`, `GET /orchestrator/runs` |
| `/runs/:runId` | Status, prompt, plan (requirements, steps by parallel group, skipped agents, gaps), steps (agent, kind, status, latencies, LLM attempts, output JSON, spec changes, warnings), result (new version, STEP/IGES downloads, validation counts, failed rules in red, flagged rules in amber, graph status), blocked gaps with the factory hint, failed error with Resume for an interrupted run, and the audit trace (loaded when opened). Refreshed every 2 s until the run ends. | `GET /orchestrator/runs/{id}`, `GET /plans/{plan_id}`, `GET /validation-runs/{id}`, `POST /orchestrator/runs/{id}/resume`, `GET /runs/{id}/trace` |
| `/designs` | All designs | `GET /designs` |
| `/designs/:designId?version=N` | Versions newest first; the version's parameters, downloads and validation runs; the six gates in order with each rule's status, measured value, limit and message; a Validate button | `GET /designs/{id}`, `GET /designs/{id}/versions`, `GET .../versions/{v}/validations`, `GET /validation-runs/{id}`, `POST .../versions/{v}/validate` |

**How the UI works around the API**

- "Interrupted" has no field of its own. A failed run whose `error` starts with
  `interrupted by a backend restart` gets the Resume button. A run that was already resumed links
  to its resumed run instead.
- The plan's requirements come from `GET /plans/{plan_id}`, because the run payload does not carry
  them.
- Pass/fail/flag counts come from the validation run, because `outcome.validation` lists only the
  failed and flagged rules.
- Versions are listed oldest first by the API. The UI asks for the last page and sorts it newest
  first.
- The run list has no start time or design name. "Started" is `created_at`, and design names are
  joined from `GET /designs`.

**Smoke test (Playwright, real models).** `frontend/e2e/smoke.spec.ts` has one test per acceptance
scenario:

- handle +10 mm ends `succeeded`, with downloads and 20 passing results;
- wall thickness 0.8 mm ends `failed_validation`, with the DFM message in red;
- a Bluetooth module ends `blocked`, with the gap and the factory hint;
- a backend outage shows the banner without a crash, then Resume on the interrupted run;
- the designs page shows demo1 v4's parameters, downloads and the six gates;
- demo1 v43's 3D model: a WebGL canvas that changes when dragged, and a reported size within 1 %
  of 30.06 x 30.06 x 227.06 mm.

Each model run takes 30 to 130 s. Playwright cannot run in the Alpine frontend image, so the smoke
test runs in the official Playwright image on the compose network:

```sh
docker run --rm --network ai-cad_default -v "$PWD/frontend":/work -v /work/node_modules -w /work \
  -e BASE_URL=http://frontend:5173 mcr.microsoft.com/playwright:v1.66.1-noble \
  sh -c 'npm ci --no-audit --no-fund && npx playwright test'
```

The image tag must match the pinned `@playwright/test` version.

- **Outage test.** The test that covers the outage waits for someone to stop and restart the
  backend. After it prints `OUTAGE_RUN <id>` and that run is `executing`, run
  `docker compose stop backend`. After it prints `OUTAGE_CHECKED`, run
  `docker compose start backend`. To skip that test, add `--grep-invert outage`.
- **Screenshots.** `-e SCREENSHOTS=1` saves 1440x900 screenshots to
  `frontend/test-results/screenshots/`.
- **What the smoke test leaves behind.** Every run it starts stays in the dev database: new demo1
  versions, one interrupted run with its resumed run, and a validation run of demo1 v4.

## 3D viewer

The design page has a **3D model** section for the selected version. You can drag to orbit,
scroll to zoom and right-drag to pan. **Reset view** fits the model again, and **Wireframe** shows
the triangles. The section also shows the size (x × y × z, mm) and the triangle count.

How it works:

1. The UI requests `GET /api/v1/designs/{id}/versions/{v}/mesh`.
2. The backend serves the mesh from MinIO when it is cached. Otherwise it reads the version's
   stored STEP file from MinIO, sends it to cad-mcp (`POST /mesh`, not an MCP tool), and caches
   the binary STL it gets back.
3. cad-mcp imports the STEP file with the same reader as the export round trip. It tessellates
   the solids at a fixed 0.1 mm chord and 0.2 rad angular deviation. So the viewer shows exactly
   the solid in the STEP file, and every older version works too. (IGES is not used.)

| | |
| --- | --- |
| Response | `model/stl` (binary, millimetres, the STEP file's own Z-up coordinates); `Cache-Control: public, max-age=86400`, `ETag` (SHA-256), `X-Mesh-Cache: hit` or `miss` |
| Cache | `meshes/<STEP artifact id>/t0.1-a0.2.stl` in the `cad-artifacts` bucket. It is not an artifact: a version still has exactly its STEP and IGES rows. A STEP file never changes, so the cache never goes stale. A different tessellation gets a new key. |
| Audit | one `design.mesh.generated` event per generation (key, SHA-256, size, triangles, bounding box, cad-mcp latency); cache hits are not audited |
| Errors | 404 for an unknown design or version, or a missing STEP file; 503 when cad-mcp or MinIO is unreachable (`The CAD service (cad-mcp) is unreachable: …`); 502 when cad-mcp cannot mesh the file |
| Cost | demo1 v43: about 5,100 triangles and 250 KB. The first request takes about 0.15 s (cad-mcp takes about 40 ms of it); later requests come from the cache |

The viewer needs **WebGL**. Without it, the section says so and suggests downloading the STEP
file. The size is still shown. three.js is loaded only with the viewer, in its own chunk (about
563 kB, 141 kB gzip), so the main bundle stays the same size. Backups include the cached meshes,
because they sit in the MinIO volume. Meshes that are lost or deleted are made again on the next
view.

## Tests

```sh
make test                                  # docker compose exec backend pytest -q
docker compose exec backend pytest -q -m real_llm  # with the real models; slow, skipped by default
docker compose exec frontend npm run build # type-check + production build
docker compose exec frontend npm test      # frontend unit tests (see "Frontend")
docker compose exec backend pytest -q -m neo4j     # graph tests against the real Neo4j
docker compose exec cad-mcp pytest -q      # CAD service tests
make e2e                                   # end-to-end against the running dev stack (below)
```

**End-to-end suite** (`backend/tests/e2e/`, marker `e2e`, skipped unless selected). `make e2e` runs
it in a one-off backend container against the running dev stack, over HTTP, with the real models.
It needs the stack up, Ollama running and the seed done. It runs nine scenarios in order:

1. handle +10 mm on demo1 v4: a new version, STEP (`ISO-10303-21`) and IGES downloads, 20 results,
   and only `handle.length_mm` changed;
2. wall 2.2 mm: `succeeded` (regression about 15.8 %, under 20 %);
3. wall 0.8 mm: `failed_validation`, with the DFM message first and the regression rule failing too;
4. "add a Bluetooth module": `blocked`, with a gap and a factory hint, and no agent or request
   created;
5. a UV-C chamber request: the UV-C agent runs spec-only, with no export;
6. a gap, then a factory request, then approval by `e2e-suite`; a new plan uses the new agent, and
   the agent is then deprecated;
7. the backend is restarted mid-run (Docker socket), the run ends `failed` ("interrupted by a
   backend restart"), and the resumed run succeeds and reuses the finished steps;
8. `GET /api/v1/audit/verify` is ok;
9. a graph rebuild of the newest demo1 version matches Postgres (features, mates, spec hash).

Each scenario takes from a few seconds to a few minutes. Everything it creates stays in the dev
database: four demo1 versions, eight orchestrator runs, one extra plan, one factory request and
one deprecated agent per pass.

To run the backend tests without Docker (Python 3.11+):

```sh
cd backend && pip install -r requirements.txt && pytest -q
```

## Known limits

- **Out of scope for now.** Four items are not done:
  - re-measuring the planner and factory similarity thresholds;
  - tuning the planner's over-inclusion;
  - auditing refused direct publishes;
  - an agents and factory page in the UI (use the API).
- **Generic agent instructions.** The small local models write generic instructions for
  factory-made agents. Sign-off is the place to improve them.
- **Sealing.** Real IPX7 sealing (pressure, material, assembly tolerances) and undercuts are not
  modelled. The sealing gate checks o-ring squeeze and groove fill against assumed limits.
- **Planner over-inclusion.** The planner sometimes includes agents that a request does not need.
  An extra step makes the run longer and can fail a run that did not need it.
- **Similarity thresholds.** The two thresholds (`planner_gap_similarity_threshold` 0.73,
  `agent_factory_duplicate_similarity` 0.80) were measured with 6 agents. They need re-measuring as
  the registry grows.
- **Regression baseline.** The baseline is the newest earlier version of the same design whose
  latest validation passed. It is not the run's base version. So the same request on the same base
  can measure a different deviation, depending on what passed since.
- **3D viewer.** The model is shown in one neutral colour, with no per-part colours, sections or
  measuring tools. The size shown is that of the mesh, which can be up to the 0.1 mm chord
  deviation smaller than the solid (for example 30.04 instead of 30.06 mm). The viewer needs WebGL.
  The first view of each version asks cad-mcp for the mesh, so it needs cad-mcp running. The cache
  has no clean-up: meshes of deleted objects, or of an old tessellation, stay until removed by
  hand.
- **Regression override.** A deviation above `regression_deviation_threshold_percent` (20) fails.
  It can only be accepted by validating again with
  `{"regression_override": {"reason": "...", "approved_by": "..."}}` on
  `POST /api/v1/designs/{id}/versions/{v}/validate`, which turns it into a flag. The UI has no
  override.

## Layout

- `config/rules.yaml` — design rules (mm / degrees), validated by `backend/app/rules.py`.
  `regression_deviation_threshold_percent` is 20.
- `backend/app/` — `config.py` (settings from env), `db.py`, `storage.py`, `graph/` (all lazy,
  no import-time I/O), `validation/` (the gates, pure functions), `api/`, `services/`, `main.py`.
- `backend/migrations/` — Alembic, `0001` to `0009`.
- `cad_mcp/` — the `cad-mcp` service (own image; rebuild after changes, the code is not mounted).
- `frontend/` — Vite + React + TypeScript UI (see "Frontend"): `src/api/` (types from the OpenAPI,
  fetch client, query hooks, status mapping), `src/pages/`, `src/components/`, `e2e/` (Playwright
  smoke test).
