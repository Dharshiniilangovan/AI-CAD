# Design knowledge graph (Neo4j)

Postgres is the source of truth. The graph is derived from it, built after every export and
rebuildable on demand (`POST /api/v1/graph/rebuild`, `POST /api/v1/graph/reconcile`). The constants
live in `schema.py`; the mapping from stored rows to nodes lives in `builder.py`.

Neo4j **Community**: one user database, single-property UNIQUE constraints on synthetic string
keys only (no node keys), no APOC. Constraints and indexes are created with `IF NOT EXISTS` at
startup (a warning is logged, and the app carries on, if Neo4j is down; the builder retries before
its first write). Every node carries `design_id` and has a RANGE index on it.

## Nodes

One Design node per design **version**. Everything else belongs to one version too.

| Label | Unique property | Other properties |
|---|---|---|
| `Design` | `key` = `{design_id}:{version}` | `design_id`, `version`, `name`, `parent_version` (absent for v1), `spec_sha256`, `created_by`, `created_at` (ISO string); flattened metrics `total_volume_mm3`, `min_wall_thickness_mm`, `margin_percent`, `head_angle_deg`, `parts_valid` (absent when unknown) |
| `Feature` | `key` = `{design_id}:{version}:{feature name}` | `name`, `type`, `design_id`, `version`, `ordinal` (stored order), `parameters_json`, `metrics_json` (JSON strings, complete), and `p_<param>` / `m_<metric>` for each numeric, boolean or string leaf (nested names joined with `_`; lists and nulls only live in the JSON) |
| `Parameter` | `key` = `{design_id}:{version}:{dotted.path}` | `name` (the dotted path, e.g. `neck.head_angle_deg`), `value` (number, string or bool), `design_id`, `version` |
| `Artifact` | `artifact_id` | `kind`, `filename`, `sha256`, `size_bytes`, `object_key`, `design_id`, `version` |
| `AgentRun` | `event_id` (the audit event id of that version's `design.version.created`) | `actor_type`, `actor_name`, `run_id` (when there is one), `ts`, `event_type`, `design_id`, `version` |
| `ValidationResult` | `key` = `{design_id}:{version}:{validation_run_id}:{rule}` | `design_id`, `version`, `validation_run_id`, `gate`, `rule`, `status` (`pass`\|`fail`\|`flag`), `measured_value` (a number; absent when nothing was measured or the measurement is yes/no, which the message states), `threshold_json` (a number, `{min, max}`, `{equals}` or `null`), `message`, `audit_event_id`, `created_at` |

## Relationships

| Relationship | Meaning |
|---|---|
| `(Design)-[:HAS_FEATURE]->(Feature)` | |
| `(Feature)-[:MATES_WITH {kind, clearance_mm}]->(Feature)` | one per stored mate |
| `(Design)-[:DERIVED_FROM]->(Design)` | to the parent version, once both exist (builds in any order) |
| `(Design)-[:HAS_ARTIFACT]->(Artifact)` | |
| `(Design)-[:VALIDATED_BY]->(ValidationResult)` | one per rule result of every validation run of the version |
| `(Design)-[:PRODUCED_BY]->(AgentRun)`, `(Artifact)-[:PRODUCED_BY]->(AgentRun)` | the run that made the version |
| `(Feature)-[:HAS_PARAMETER]->(Parameter)`, `(Design)-[:HAS_PARAMETER]->(Parameter)` | see below |

## Mapping rules (these are data-driven; change them in `builder.py`)

**Parameters.** A Parameter node exists for every scalar leaf of the stored spec (27 for the default
design). A feature's own parameters have bare names (`length_mm`), so each feature type has a source
table saying which spec leaf they are (`boss` -> `neck.*`, `socket` -> `head_coupling.*`,
`seal_groove` -> `seal.*`, ...; `end_cap.length_mm` is `handle.end_cap_length_mm`;
`brush_head.stem_diameter_mm` is `head_coupling.stem_diameter_mm`). The feature gets a
`HAS_PARAMETER` edge to that node. A spec leaf can have several owners (the two seal grooves share
`seal.groove_depth_mm`). Leaves that no feature uses hang off the Design. A feature parameter with no
spec leaf (an unknown feature type) becomes a Parameter named `features.<feature>.<param>`.

**Mates.** Stored mates name parts, not features (`handle_body.cavity_opening`). Each endpoint is
resolved as: an exact feature name; else the alias table (`MATE_ENDPOINT_ALIASES`); else the part
after the last dot if it is a feature name. An endpoint that resolves to nothing fails the build with
an error naming the mate and the endpoint (HTTP 422 from `rebuild`, `graph.build.failed` in the audit
trail). Mates sharing endpoints and `kind` collapse into one edge.

## Writes

One write transaction per version: MERGE every node on its unique key (`SET n = props`), delete the
version's nodes that are no longer in the source, delete and recreate its outgoing edges, relink
`DERIVED_FROM` to the parent and from already-built children. All values are query parameters; labels and
relationship types are constants.

Builds of the same version run one at a time (a Postgres advisory lock taken before the source is
read), so a slow build cannot overwrite the results of a newer one.

## Validation results

Postgres (`validation_runs`, `validation_results`) is their source of truth, like everything else
here: a rebuild restores every result of every run of the version, and removes a `ValidationResult`
node that has no row. `graph_service.add_validation_result` mirrors a single existing row without a
full build; normal validation does not use it, it schedules a build of the version after its commit.

`reconcile` only looks for versions with no Design node. If Neo4j was down while an already-built
version was validated, `rebuild` that version to bring its results in (the missed build is in the
audit trail as `graph.build.failed`).
