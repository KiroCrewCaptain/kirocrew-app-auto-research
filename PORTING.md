# Porting notes: built-in → external app

This repository was ported from Kiro Crew's built-in Research Lab at KiroCrew
`main` `4bb268b4e9`:

- the backend, `src/kiro_crew/apps/builtins/auto_research/` (`app.json`,
  `handlers.py`, `session_keys.py`, `subquestion_queue.py`,
  `workflow_template.py`, `campaign/*.py`, and its own
  `tests/test_windows_support.py`);
- the dashboard page, `website/src/apps/auto-research/` (`ResearchLabPage.tsx`,
  `GrillTree.tsx`, `grillTreeModel.ts` and three tests), and its store art,
  `website/public/app-assets/auto-research/`;
- the `apps.autoResearch.*` strings of `website/src/i18n/locales/*.json` (plus
  `en.manual.json`);
- the tests: every `test/test_auto_research*.py`, `test/auto_research_helpers.py`,
  `test/auto_research_handlers_coverage_helpers.py`, `test/test_subquestion_queue.py`,
  the Research Lab cases of `test/test_artifacts_store_off_loop.py` and
  `test/test_owner_only_files.py`, `website/src/test/ResearchLabPage*.test.tsx`
  and `website/src/test/grillTreeModelCov80.test.ts`.

It was then brought up to KiroCrew `main` `b81cf5a3ac`: every change to those
paths since the snapshot is ported (see "Wheel-copy changes since the snapshot"
below). Since release `0.1.3` the backend reaches Kiro Crew only through public
surfaces: the App Kit context its hooks are handed and the backend SDK
(`kiro_crew.apps.backend_sdk`), named in `backend/_host.py` alone (see "Every host
surface is public"); no private gateway name is left in the tree.

Paths with a line number below refer to the snapshot commit. A **gap** is something the
built-in gets from Kiro Crew that an external app has no public way to get yet;
closing one is a Kiro Crew change (a generic, app-agnostic App Kit seam), not a
change here.

## What carried over unchanged

- `app.json` `name` (`auto-research`), `author`, `permissions` (`api`: the app's
  own `/api/apps/auto-research` plus the exact `=/api/knowledge/ingest` and
  `=/api/artifacts`; `agentTurns`, `chatSlots`, `workerAutoApprove`;
  `workflows: ["research"]`: what the wheel copy declares), `platform`,
  `defaultEnabled: false`, and every display field (`displayName`,
  `description`, `tags`, `highlights`, `useCases`, `configuration`).
  `tests/test_manifest_contract.py` compares them with the built-in's manifest
  (`tests/fixtures/builtin-app.json`), because adoption refuses a manifest that
  widens a grant or forces the app off. The `version` is this repository's own
  release (see "Releases"), never below the built-in's: once Kiro Crew deletes
  its copy no wheel version is left to match, and the pin row names a commit.
- The whole campaign engine: `campaign/{untrusted,storage,lifecycle,publication,exploration,agent_mode,workflow_mode,watchdog,grill}.py`,
  `subquestion_queue.py`, `workflow_template.py` and `session_keys.py` are the
  built-in's files with their imports changed (and the few call sites below).
  Every route's method, path, validation, status codes and response shape; the
  SQLite schema and its migrations; the per-campaign transition lock and the
  run-generation fence; the watchdog's stall, trust-expiry and settlement rules;
  the worker prompt and the `kirocrew-research` agent it runs on; the Dynamic
  Workflow template.
- The `handlers` facade: every historic `handlers.<name>` still resolves, and a
  patch through it reaches the owning component
  (`tests/test_auto_research_facade.py`, `test_auto_research_campaign_contract.py`).
- Where campaigns live on disk: `<data home>/workspace/research/<campaign id>/`
  (the brief, `FINDINGS.md`, the cycle files, `worker_done.json`, the
  sub-question queue), derived from `ctx.data_dir` (`_host.data_home`). A
  campaign whose worker the built-in or an earlier release opened keeps its
  `research-<id>` slot and its history (Kiro Crew's pin row names `research-` as
  a legacy slot-key prefix); a campaign first started by `0.1.3` or later gets
  `auto-research-<id>`, the `ctx.chat_slots` key grammar. Which one a campaign
  uses is recorded on its row (`worker_slot_key`).

## What changed, and why

| Built-in | Here | Why |
|---|---|---|
| No `backend` in `app.json`; routes registered by the `BUILTIN_NAMES` loop (`src/kiro_crew/apps/builtins/__init__.py:5`, `dashboard/routes/system.py:235-239`) | `"backend": {"hooks": {"routes", "on_startup", "on_shutdown"}}`, all three in `backend/handlers.py` | The built-in boot loop is for built-ins only. An external app's routes go through the gateway's `RouteRegistry`, its lifecycle through the hook dispatcher. |
| `register_routes(app)` adding 16 absolute routes and appending `app.on_startup` / `app.on_shutdown` (`handlers.py:1042-1086`) | `register_routes(ctx) -> list[Route]` (`handlers.ROUTES`, relative paths), `on_startup(ctx)`, `on_shutdown(ctx)` | The `hooks.routes` contract. `Route` is the app's own frozen dataclass (`backend/_host.py`), accepted structurally from App Kit level 1. The handlers keep their one-argument shape; the registry's `(request, ctx)` call goes through a thin adapter that looks the handler up by name at call time. |
| The grill's `LLMPool` and the watchdog task stored on the aiohttp app (`handlers.py:1071`, `:1081`), `app.setdefault("_bg_tasks", set())` (`:1045`, `:931-934`) | The watchdog task held in `_runtime._watchdog_task`; no pool and no ingestion task (see "Every host surface is public") | The gateway's application is frozen once it serves; an app must not write to it. |
| The watchdog read the dashboard state from the app it was started on | `on_startup` starts it on `ctx.http_app` (the same gateway application, granted because the manifest declares routes) | Without `ctx.http_app` no campaign is watched, and health says so. |
| The watchdog kept polling while the app was disabled and suspended every research loop and its slot trust (`campaign/watchdog.py:395-412`) | Nothing is suspended by the app: a disable stops every AutoNudge loop on the app's slots (`app_disabled`) and revokes its worker grants at the gateway. `on_shutdown` stops the watchdog and drops the app's own grant records; after the next start the watchdog revives an `app_disabled` or `manual` stop and grants the worker again | The host does what the built-in did by hand, through its own teardown, for every app (`apps/app_loops.py`, `worker_auto_approve.revoke_app`). Forgetting the records keeps the revoke from reading as a person's after a re-enable (`tests/test_host_seams.py::TestShutdown`). |
| `campaigns.db` at `<data home>/apps/auto-research/campaigns.db` (`campaign/storage.py:50-54`) | `<data home>/apps/auto-research/data/campaigns.db` (`ctx.data_dir`, `storage.data_db_path`), where the built-in now keeps it too (KiroCrew #32650) | An update or an adoption keeps only `data/` (and the app secret) of an app's directory; a file beside `app.json` is deleted with the old tree. `storage.py`'s location and copy code is the built-in's #32650 code: a database still beside `app.json` stays in use until a copy is published (`db_path`), is copied in once per process before the first connection opens (SQLite online backup, so rows still in the `-wal` come along; owner-only staging file; `PRAGMA quick_check`; published with a hard link, so a database already in `data/` is never replaced; a lock held on the old file for 5 s gives up), and the old file and its sidecars are removed once the copy is published. A link at the old name is an operator's redirection and stays in use. The built-in runs that copy from a startup hook on every start, enabled or not; this copy's hooks run only while the app is enabled, so it runs from the first `_get_db`. See gap 1. |
| Absolute self-imports `kiro_crew.apps.builtins.auto_research.*` (`handlers.py:31-211`, every `campaign/*.py`), and the facade's dotted owner names (`handlers.py:213`) | Relative imports; `_CAMPAIGN = f"{__package__}.campaign"` | Hook files load into a synthetic package named after the app (App Kit `manifest-reference.md`, "Importing your own modules"); `tests/test_manifest_contract.py` loads the hooks through the gateway's own module loader. |
| `kiro_crew.security.{redact,redact_credentials,redact_exfiltration_urls}` with an import-failure flag (`campaign/untrusted.py:17-25`) | `ctx.scrub.outbound(text).text` (`_host.scrub_text`) | The level-0 scrub seam: the gateway's active policy on top of the same baseline passes. No context, no scrubber, a scrubber that raises or returns no text: every string is masked (`[REDACTED]`), and a worker slot's title falls back to its key. The facade no longer has `redact_credentials` / `redact_exfiltration_urls`; it has `redact`. |
| `sel().log_api_access(caller="auto_research", operation=…, **extra)` (`campaign/lifecycle.py:76-97`) | `ctx.audit.record(operation, outcome, resources=…)` through the same `lifecycle._audit` (`_host.audit_log`) | The level-0 audit seam. Rows now read caller `app:auto-research` and operation `auto-research.<verb>` (the built-in wrote `auto_research` / `<verb>`); the extra fields (`parent=`, `slug=`, `source_id=`) are appended to `resources`. No audit seam is a logged warning, as a missing SEL module was. |
| `kiro_crew.apps.manager.is_app_enabled` (`campaign/watchdog.py:37`) | `_host.is_app_enabled`, which reads `ctx.lifecycle.is_enabled()` of the bound context (App Kit level 2, KiroCrew #32648); `False` with no lifecycle seam, and for any name but this app's | The public seam for the app's own switch, so no private `apps.manager` name is reached. A watchdog that cannot tell stands down rather than drives loops, and `register_routes` reports it. |
| `slot._trust = True/False`, the session's cached `approval_policy` and, since KiroCrew #30864, `revoke_slot_trust` (`campaign/agent_mode.py`, `campaign/watchdog.py`) | `ctx.auto_approve`: `hold(slot, "campaign-<cid>", ttl_secs=<time left of the 24 h cap>)` at launch and on a new slot object, `release(name, slot)` at the cap, and `holds(slot, name)` (App Kit level 37) for a person's revoke | A scoped grant on the app's own slot, SEL-audited, re-checked on every approval, capped at 24 h by the gateway and ended on a disable. The app never reads or writes `slot._trust` or `slot._trust_scope`. |
| `session_directive_apply_monitor` importing the built-in's `is_owned_research_slot`; since KiroCrew #28338 the built-in's `seams.py` registering it as core's `stopped_loop_tombstone` provider | `backend/seams.py:register(registry)`, which Kiro Crew calls itself from the adopted tree (`backend.seams:register`, App Kit level 33), with a registry that takes this app's own id alone; the predicate accepts both worker-key spellings | Core asks the seam, never the app, and the app's own hooks hold no registry. See gap 2. |
| `kiro_crew.atomic_write.atomic_write` (`subquestion_queue.save_queue`, KiroCrew #28529) | `_fs.atomic_write`: the backend SDK's `atomic_write` | The unique staging name keeps two writers of one campaign apart, and the gateway's helper retries the Windows sharing-violation window. |
| `kiro_crew.knowledge.store.{PENDING_REASON_PROP,PENDING_REASON_IMPORT_BUDGET}` (`campaign/publication.py`, KiroCrew #32528) | Nothing: the upload route answers `429` (`import_budget_exceeded`) before it adds a source | The app writes no Knowledge Library rows; see the behavior changes. |
| `kiro_crew.llm_helpers._extract_json_of_type` (private, `campaign/grill.py:16`) | `backend/_json.py`, the same function | Pure, no policy; the grill's tests pin it. |
| `kiro_crew.dashboard.handlers._shared.string_field_error` (`handlers.py:487`, `:962`) | `handlers.string_field_error`, the same 400 | A few lines. |
| `kiro_crew.atomic_write.read_json_or`, `kiro_crew.owner_only_files.*`, `kiro_crew.sqlite_wal.enable_wal` (`campaign/storage.py:23-32`, `subquestion_queue.py:34`, `campaign/workflow_mode.py:35`) | `backend/_fs.py`: the backend SDK's `mkdirs_owner_only`, `ensure_owner_only_dir`, `owner_only_opener_for`, `prepare_owner_only_sqlite`, `atomic_write` and `read_json_or`; the WAL switch and SQLite's sidecar names are the app's own | See gap 6. |
| `kiro_crew.on_loop_db.OnLoopDBGuard` (`campaign/storage.py:25`) | `storage.OnLoopDBGuard`, the app's own: strict on `KIROCREW_STRICT_ON_LOOP_PERSIST` (or `KIROCREW_DEV_MODE`), else one throttled warning | A few lines with no policy of the gateway's; every call site is offloaded already. |
| `kiro_crew.platform_compat.{is_link_or_junction,unlink_link_or_junction}` (`campaign/agent_mode.py:46`) and `platform_compat.awake_now` (`campaign/watchdog.py:27`) | `backend/_compat.py`: the link checks restated, the clock the backend SDK's `awake_now`, else `time.monotonic` | Small and policy-free. `watchdog.platform_compat` is still the name a test stands in for. |
| Logger `kiro_crew.apps.builtins.auto_research.handlers` (`campaign/__init__.py:38`) | `kirocrew.app.auto-research`, for the facade too | The app logger namespace. An operator filter on the old name needs the new one. A background gateway writes it to `gateway.log` (its file handler is on the root logger); a gateway run in the foreground attaches that handler to `kiro_crew` only, so there the app's warnings reach stderr and not the file, as every app's do. |
| GET routes answered HEAD too (aiohttp's `add_get`) | GET only | The registry dispatches the five methods a record may name. Nothing in the page sends HEAD. |
| (none) | `GET /models`, answered with `ctx.model_list(request)` | See gap 4. |
| `iconUrl` / `heroImage*` as absolute `/app-assets/auto-research/*.svg`, `screenshots` `/app-assets/…` (`app.json:33-46`) | `iconPath` / `heroImage*` / `screenshots` as repo-relative PNGs under `assets/` | A registry app's art is repo-relative, and the catalog's publish step refuses SVG for a non-builtin source. The PNGs were rendered from the built-in SVGs (kept beside them): the icon at 512×512 on an opaque tile with `--ico-a` / `--ico-b` resolved to fixed colours, the heroes at 1200×675 and the detail heroes at 1200×288. |
| `ui.pages` `[{"route": "/auto-research", "label": "Research Lab", "icon": "FlaskConical"}]`, page compiled into the dashboard (`app.json:28-32`, `website/src/apps/builtinRegistry.ts:53`) | `ui.entry: "dist/index.mjs"` (a committed ESM bundle built from `ui/src/`), `ui.pages` `[{"route": "/apps/auto-research", "label": "Research Lab"}]`, no `icon` | An installed app ships its page as a bundle AppHost loads. The legacy `/auto-research` route and `FlaskConical` glyph of an adopted record come from Kiro Crew's adoption pin, never from this manifest. |
| App Store copy keys in the dashboard catalogs (`website/src/components/appstore/appManifest.ts:99-114`) | `l10n` block in `app.json` for the 11 non-English locales | The listing copy travels with the app. It is the `apps.autoResearch.manifest` subtree of `ui/i18n/<locale>.json`, kept equal by a test. |
| No `minKiroCrewVersion` | `"minKiroCrewVersion": "0.15.0"` (since 0.1.4; `0.13.0` before) | The first stable Kiro Crew release with App Kit level 37 (`backend/_host.py`: `REQUIRED_SDK_LEVEL` 35, `LOOP_CONTROL_SDK_LEVEL` 37); 0.14.x ships level 20, where campaign files, workers and exports are refused. `0.13.0` was the first with App Kit level 1 (structural route records): a 0.12.x route registry skips every record that is not its own `AppRoute` class. |
| No `license` | `"license": "Apache-2.0"` | The repository's license, stated for the catalog. Not a field adoption compares. |

## Every host surface is public

Nothing in `backend/` or `workflows/` but `backend/_host.py` names `kiro_crew`,
and `_host.py` names one module, the backend SDK (`kiro_crew.apps.backend_sdk`),
lazily and by name through `importlib`, so a missing name never breaks the load
(`tests/test_no_host_imports.py`). Nothing reads an attribute off the dashboard
state either: `request.app["state"]` is only handed on to `ctx.chat_slots`. Every
SDK name and context seam used is published by App Kit level 35 at the latest
(`_host.REQUIRED_SDK_LEVEL`), and the package's own `SDK_LEVEL` is checked as well
as the context's: below it every SDK name and seam reads as absent. Two names come
from level 37 and are feature-detected on the object the seam returns: the
AutoNudge view's `update` and the grant handle's `holds`. A pin of this tree needs
`minAppSdkLevel` 37.

| Built-in import or use | Here | App Kit level | Without it |
|---|---|---|---|
| `kiro_crew.owner_only_files.{mkdirs_owner_only,ensure_directory,prepare_owner_only_sqlite,write_text_owner_only_in_home}`, `kiro_crew.atomic_write.{atomic_write,read_json_or}` | backend SDK `mkdirs_owner_only`, `ensure_owner_only_dir`, `prepare_owner_only_sqlite`, `owner_only_opener_for`, `atomic_write` (`mode=0o600` for the report file), `read_json_or` (`_fs.py`) | 7, 22 | The write is refused (`HostCapabilityMissing`); a tolerant read answers its default |
| `kiro_crew.sqlite_wal.enable_wal`, `owner_only_files.SQLITE_SIDECAR_SUFFIXES` | The app's own WAL switch and SQLite's own sidecar names (`_fs.py`) | none | n/a |
| `kiro_crew.platform_compat.awake_now` | backend SDK `awake_now` (`_compat.py`) | 22 | `time.monotonic` |
| `kiro_crew.on_loop_db.OnLoopDBGuard` | The app's own guard (`campaign/storage.py`) | none | n/a |
| `kiro_crew.dashboard.handlers.api_models` | `await ctx.model_list(request)`, returned as is | 26 | The picker offers only "Default (inherit)" |
| `kiro_crew.knowledge.llm_pool.LLMPool` (grill, report draft) | `await ctx.turns.run_oneshot(prompt, label="grill"/"report", on_behalf_of=request)` (`_host.oneshot`) | 2 (`on_behalf_of` 26) | The grill reports "unavailable" (the page offers manual sub-questions) and the report renders FINDINGS.md mechanically |
| `state.knowledge_store`, `request.app["knowledge_pipeline"]`, `kiro_crew.knowledge.ingestion.{ImportChunkBudgetError,FileTooLargeError}`, `knowledge.store.PENDING_REASON_*` | `POST =/api/knowledge/ingest` (multipart `file`, `research-lab-<cid>.md`) with `await ctx.app_token()` as the `mc_token_<port>` cookie against `ctx.gateway_origin()` (`_gateway_api.py`); the answered `source_id` recorded on the campaign row | 5 | `to-knowledge` answers 503 with the reason; `knowledge-status` answers from the row |
| `kiro_crew.artifacts.{ArtifactStore,ArtifactNotFoundError}` | `POST =/api/artifacts` with the app's own report file (`<data_dir>/reports/<cid>.html`) as `source_path`, and `GET =/api/artifacts?source_path=` to find it again | 5 | `to-artifact` answers 503 with the reason and `report-status` answers `{slug: null}` |
| `kiro_crew.apps.seams.{register,SEAM_STOPPED_LOOP_TOMBSTONE}` | `backend.seams:register(registry)`, called by Kiro Crew from the adopted tree with a registry for this app's id alone | 33 | Nothing answers the seam; see gap 2 |
| `state.get_or_create_slot`, `state.get_slot`, `state._slots`, `slot.model = ...`, `slot.title`/`_titled`, `state.push_slot_title`, `state.push_slots_update`, `state.conversation_log.set_title` with `chat_utils.slot_history_key` | `ctx.chat_slots`: `get`, `restore(adopt_closed=True)`, `open(model=, agent="kirocrew-research")`, `set_model`, `set_title`, `status` | 7, 24 | Agent mode refuses to start: the campaign settles FAILED with the reason |
| `kiro_crew.autonudge.get_instance`, its stop-reason constants, `svc.add(admission_check=...)`, `svc.get_by_slot`/`list_all`/`remove`/`update` | `ctx.chat_slots.arm_nudge`, `nudges(state)` (`get_by_slot`, `remove`), `nudge_stop_reasons()`, and `nudges(state).update(loop_id, active=, stopped_reason=)` | 7, 24, 37 (`update`) | Without the view or its `update`, agent mode refuses to start; a pause falls back to removing the loop |
| `slot._trust`, `chat_utils_slots.{effective_session_key,revoke_slot_trust}`, `state.sessions.set_approval_policy` | `ctx.auto_approve.hold(slot, "campaign-<cid>", ttl_secs=...)`, `release`, and `holds(slot, name)` | 2, 37 (`holds`) | No grant: the worker asks for each tool approval. Without `holds`, a person's revoke is not detected, and the same slot object is never granted again |
| `request.app["state"]` read for the slot's `model_withheld` and `served_model` | The same two display fields, read off the slot `ctx.chat_slots.get` answers | 7 | `null` / `""` ("not known") |

### Fail closed

When the gateway lacks a piece, the operation that needs it is refused or
degraded, never run some other way, and `register_routes` reports the reason
through `ctx.health` (`_host.capability_issues`): no scrubber masks every string,
no lifecycle seam stands every campaign down, no SDK name refuses the file write,
no chat slot seam or loop control settles an agent-mode start FAILED with the
reason, no origin or app token refuses an export with a 503.

## Remaining gaps

1. **Closed: the campaigns database is in `data/`.** The built-in kept
   `campaigns.db` beside `app.json`, which an adoption swap retires with the
   old tree. KiroCrew #32650 (on `main`) moved the built-in's database into
   `data/` itself, copied on every gateway start from a startup hook that runs
   enabled or not, and this copy uses the same location and the same copy
   code. The copy reaches only users who start a release carrying #32650
   before the release whose adoption swap runs, so Kiro Crew's swap refuses a
   record with anything beside `app.json` it would retire
   (kirodotdev/KiroCrew#36321, app-kit-platform.md, "What the swap keeps is
   `data/`"): such a record keeps running the built-in, whose startup hook
   moves the database, and the next start adopts. That refusal replaces
   `test/test_auto_research_db_location.py::
   test_auto_research_is_not_pinned_while_the_swap_can_retire_its_old_database`
   (now `test_the_adoption_swap_waits_while_the_old_database_is_beside_app_json`),
   and it is on Kiro Crew `main`, so the `auto-research` pin row may land there;
   it must not land on a release branch that lacks #36321.
2. **Closed: core no longer imports the app.** KiroCrew #28338 replaced the
   monitor's import of `is_owned_research_slot` with core's app-keyed
   `stopped_loop_tombstone` seam (`kiro_crew.apps.seams`). This copy answers it
   from `backend/seams.py`, with the same predicate over both worker-key
   spellings and the same provenance. Kiro Crew registers it itself: from App Kit
   level 33 it loads `backend.seams:register` from an adopted tree under pin
   trust, in every process, and hands it a registry that takes this app's id
   alone (app-kit-platform.md § 30), so it answers whether or not the app is
   enabled, as the built-in's did. The app's own hooks register nothing: they hold
   no registry, and a private one is not reached. While the wheel still ships the
   built-in, its `seams.py` answers for the same app id and slots. A fresh install
   that is not an adopted record has no provider: a worker's `autonudge_stop`
   then removes its loop like any other legacy loop's, and the watchdog reads the
   worker's deliberate finish from its `worker_done.json` marker alone.
3. **The research agent is core's.** The worker runs on `kirocrew-research`,
   a service agent Kiro Crew materializes on every boot from its own prompt and
   tool set (`agent_materialization/service_agents.py:446-462`,
   `agent.py:1411`, `agent_parts/spec_rebuild.py:828`). Removing it from core
   needs an app agent with the same restricted tool set (no sub-agent tools)
   shipped by this app, which changes the agent's materialized name and so the
   spec of every existing worker slot; it is left as is for this wave.
4. **Closed: model list.** The built-in page read the dashboard's shared
   `useAvailableModels()` (`ResearchLabPage.tsx:11`, `:178`, `:399`), which
   calls `GET /api/models`. That path is outside this app's API grant, and
   adoption refuses a widened grant, so the page asks the app's own
   `GET /models`, which answers with `ctx.model_list(request)` (App Kit level
   26): the dashboard's own answer to the same request, returned as is.
5. **Closed: dashboard internals behind each campaign.** The worker slot, its
   title, model pin and AutoNudge loop go through `ctx.chat_slots`
   (`permissions.chatSlots`), its bounded auto-approve through `ctx.auto_approve`
   (`permissions.workerAutoApprove`), the grill and the report draft through
   `ctx.turns.run_oneshot` (`permissions.agentTurns`), and the two exports
   through the Knowledge Library upload and the artifact create routes the
   manifest declares, with the app token. The wheel copy declares the same
   permissions, so adoption widens nothing (app-kit-platform.md § 33,
   "Permission parity"). What is left:
   - The loop controls are App Kit level 37 (`nudges(state).update`,
     `auto_approve.holds`). Before them, agent mode refuses to start and a
     revoke is not detected; the pin needs `minAppSdkLevel` 37.
   - The page's "model fell back" notice reads `model_withheld` and
     `served_model` off the slot object `ctx.chat_slots.get` answers: display
     fields of the slot's sidebar row, not in `status()`. A host that drops them
     shows "not known".
   - The Knowledge Library offers an app no read, so `knowledge-status` answers
     from the source id the upload returned, recorded on the campaign.
6. **Closed: file helper drift.** `backend/_fs.py` uses the backend SDK's
   owner-only helpers, its atomic write and its tolerant JSON read, and restates
   none of them, so the gateway's refusal to act through a symlinked directory
   inside the data home, its hard-link publish of a new database and its Windows
   sharing-violation retries all apply. A gateway without an SDK name refuses the
   write. Only the WAL switch and SQLite's sidecar names are the app's own.
7. **Execution trust.** A built-in's in-gateway Python is exempt from the
   third-party execution gate (`apps/execution.py:694-709`, `is_builtin_app`).
   This copy's hooks load only when the operator trusts it
   (`agent.apps_trusted`, or `agent.apps_allow_third_party`). For an existing
   user Kiro Crew's adoption writes that grant for this repository; a fresh
   install goes through the normal trust dialog.
8. **Styles.** The page keeps the built-in's Tailwind utility class strings.
   They render because the dashboard's stylesheet still carries them while the
   compiled built-in page ships with Kiro Crew.
9. **Store listing localization.** The catalog's publish step does not carry
   `l10n` yet, so a store row that is not installed shows the English fields.
10. **Sidebar icon on a fresh install.** The `FlaskConical` glyph and the
    `/auto-research` route are shown only for an adopted record (from Kiro
    Crew's pin). A fresh install lives at `/apps/auto-research` with the
    `iconPath` image.
11. **Built-in-only references left in core.** `platform/defaults.py`
    (`bundled_app_names`), `security_posture.py`, the packaged user doc
    `src/kiro_crew/docs/research-lab.md`, `docs/apps.md`,
    `data/tips_catalog.json`, the spec `docs/system-specs/modules/research-lab.md`,
    and the ratchet rows in `test/integration/test_boot_smoke.py`,
    `test/test_lazy_data_home_paths.py`, `test/test_core_path_redact_before_bound.py`,
    `test/link_screen_sites.py` and `scripts/check_sync_io_in_async.py` name the
    built-in. They go when the built-in does; the user doc and the spec belong in
    this repository then. None of them is imported by or reaches this copy, and
    this copy names no private gateway name: the pin tool finds no gap in it
    (app-kit-platform.md § 40).
12. **Owner gate.** The built-in's routes required an authenticated dashboard
    caller (`_require_auth`), not the dashboard owner, and this copy keeps that:
    `ctx.require_owner` is not called. Tightening it would change who may run a
    campaign on an existing install, which this port does not decide.

## Behavior changes in 0.1.3

Moving onto the public seams changes what a person can see in these places:

- **The worker's slot key.** A campaign first started by `0.1.3` or later runs its
  worker as `auto-research-<cid>`, the `ctx.chat_slots` grammar. A campaign that
  had started before keeps `research-<cid>` and its transcript (the schema
  migration records that key on every started agent-mode row). If that slot is
  gone (no live slot, no transcript saved as the app's), the campaign goes on
  with a new worker under `auto-research-<cid>`. On a Kiro Crew whose pin row
  names no legacy prefix, a legacy campaign's start settles FAILED with "Fork
  the campaign to continue it in a new one."
- **A start the gateway cannot serve settles FAILED with its reason.** Without
  `ctx.chat_slots`, AutoNudge, the level-37 loop control, or when `arm_nudge`
  refuses, the start or Resume leaves the campaign FAILED with an error message
  the page shows, as workflow mode already did without `ctx.workflows`. The
  built-in left it RUNNING with no worker until the watchdog failed it.
- **Every worker loop has a runtime ceiling.** `arm_nudge` bounds an app loop by
  the owner's `monitoring.max_runtime_secs` (7 days as shipped). A loop that
  spends it stops with `runtime_budget`, and the campaign settles STOPPED with
  "reached the runtime limit Kiro Crew sets for loops; findings are preserved.
  Resume to continue."
- **A loop stopped at its own cycle cap settles the campaign COMPLETE**, as the
  watchdog's own count of findings does; the built-in revived it.
- **Only two stops are revived.** The watchdog revives a loop the app paused
  (`manual`) or a disable stopped (`app_disabled`). A loop the gateway stopped for
  any other reason (an approval stall, a stop sentinel, a refused model) stays
  stopped, and the campaign settles by the stall verdict after the unresponsive
  deadline ("No activity ... Resume to continue"); the built-in revived it.
- **Verdict markers carry the app's name.** A settling run pauses its loop with
  `campaign_<status>`, which the gateway stores as
  `app:auto-research:campaign_<status>`; a loop the built-in paused with the bare
  marker is still read.
- **A disable is the gateway's.** The app no longer pauses its loops or clears
  trust on `on_shutdown`: the gateway stops the loops (`app_disabled`) and ends
  the grants. After a re-enable the watchdog revives those loops and grants the
  workers again.
- **The worker's auto-approve is a scoped grant.** `ctx.auto_approve.hold` grants
  for the time left of the run's 24 h cap; the gateway re-checks it on every
  approval and ends it on a disable. The app no longer writes the session's
  `approval_policy` itself. The `campaign_auto_approve` audit row is written only
  when the grant took, and a refused grant is not asked again on the same slot
  until a start or Resume. On a Kiro Crew without `holds` a person's revoke is not
  detected (the campaign keeps running and its tools ask for approval).
- **Audit rows.** `campaign_trust_reestablished` now means a grant was held again
  on a new slot object; nothing else changes in the rows' wording.
- **Add to Knowledge.** The findings are uploaded through the library's upload
  route as `research-lab-<cid>.md`, so the library lists the source under that
  file name (the built-in named it "Research: <question>"); no
  `findings_for_knowledge.md` copy is written into the campaign directory. A
  spent import budget answers `429` and adds nothing, so the person tries again
  (the built-in added the source and parked it `pending`). The library offers an
  app no read, so whether a campaign is in the library is answered from the
  source id the upload returned, recorded on the campaign: a source the person
  deleted in the library still reads as added (and a second add answers `409`),
  and a campaign added before `0.1.3` reads as not added, so adding it again
  makes an upload source beside the old one. A repeated upload of one campaign
  reuses its source row (the route files it by file name).
- **Export as artifact.** The report is written to the app's own data directory
  (`reports/<cid>.html`) and saved through the artifact create route with that
  file as `source_path`, whose dedup makes each later export a new version of the
  same artifact. An artifact a release before `0.1.3` exported has no source
  path, so the first export after the update makes a new artifact (the old one
  stays in the library), and report-status finds an old slug in the whole list.
- **The question planner is a one-shot.** The grill and the report draft run as
  `ctx.turns.run_oneshot` calls on the tool-less `kirocrew-lite` agent, charged to
  the person whose click they answer. A one-shot starts a fresh session per call,
  so the planner waits up to 60 s (the warm pool's budget was 18 s).
- **A fresh install has no stopped-loop provider** (gap 2): a worker's
  `autonudge_stop` then removes its loop, and its deliberate finish is read from
  `worker_done.json` alone.

## Releases

| Release | What it carries |
|---|---|
| `0.1.0` | The port of the built-in at KiroCrew `4bb268b4e9`, brought up to `b81cf5a3ac`: the data-directory database and `ctx.lifecycle` |
| `0.1.1` | The built-in's fixes up to KiroCrew `4e4bba39ea` |
| `0.1.2` | The built-in's fixes up to KiroCrew `46f62deab7`; later, unreleased on their own: the declarations the wheel copy carries (the Knowledge Library upload, the artifact create, `agentTurns`, `chatSlots`, `workerAutoApprove`, the `research` workflow) and workflow mode on `ctx.workflows` |
| `0.1.3` | Every host surface is public: the backend reaches Kiro Crew only through the App Kit context and the backend SDK, with no private gateway name left. The worker runs on `ctx.chat_slots` and `ctx.auto_approve`, the planner and report draft on `ctx.turns.run_oneshot`, the model list on `ctx.model_list`, and the two exports on the declared host routes with the app token; the stopped-loop provider is registered by Kiro Crew through `backend.seams:register(registry)`. See "Behavior changes in 0.1.3". It needs App Kit seam level 37 on the host that adopts it (`minAppSdkLevel` 37: `nudges(state).update` and `auto_approve.holds`, kirodotdev/KiroCrew#45836), and the wheel's declarations of `chatSlots` and `workerAutoApprove` (kirodotdev/KiroCrew#45824) |
| `0.1.4` | `minKiroCrewVersion` `0.15.0`, the first stable Kiro Crew release with App Kit level 37: `0.1.3` said `0.13.0`, so a 0.14.x Kiro Crew (level 20) installed it and then refused its campaign files, workers and exports |

## UI

The page is `ui/src/`, ported from `website/src/apps/auto-research/` with the
same markup, class strings and behaviour. `npm run build` in `ui/` writes the
committed `ui/dist/index.mjs`; CI rebuilds it and fails on a difference. Every
request goes through the host's scoped client (`useAppApi().raw`, handed to
`setTransport` by the root), so a path outside `permissions.api` is refused in
the browser; the backend's `error` sentence is read back out of the client's
refusal, as the dashboard's client gave the built-in page. The campaign stream
is still a same-origin `EventSource` on the app's own path (the scoped client
has no streaming call). Strings are `t()` over `ui/i18n/<locale>.json` for all
12 dashboard locales, under the dashboard's own key paths
(`apps.autoResearch.*`), plural forms by `Intl.PluralRules`.

| Built-in | Here |
|---|---|
| `api/client` `research*` endpoints | `ui/src/api.ts`, the same names over the scoped client |
| `components/ui` `Btn`, `Clickable`, `Modal`, `MarkdownRenderer`, `ErrorNotice` | The same components from `@kirocrew/app-sdk/ui` |
| `components/SimpleSelect` | `Select` from `@kirocrew/app-sdk/ui` (a native `<select>` on an older host) |
| `hooks/useImeGuard` | `useImeGuard` from `@kirocrew/app-sdk` |
| `components/RadioChipGroup` (`RadioChipGroup`, `radioChip`) | `ui/src/RadioChipGroup.tsx`, the dashboard's file unchanged (the SDK's UI package has no radio group) |
| `hooks/useAvailableModels` | `ui/src/models.ts`, over the app's `GET /models` (gap 4) |
| `utils/clipboard.copyToClipboard` | `ui/src/clipboard.ts`: the async clipboard API, else `execCommand('copy')`; it drops the dashboard's embedded-pane relay |
| `i18n/t.i18nT` with keys in the dashboard's catalogs | `ui/src/i18n.ts` over the app's own catalogs |
| `react-i18next` `Trans` (the grill tree's recommendation line) | `Trans` in `ui/src/i18n.ts`, for the one shape the page uses: each self-closing tag (`<value/>`) in the message renders the component of that name |

## Tests

| Built-in test | Here | Change |
|---|---|---|
| `test/test_auto_research*.py`, `test/test_subquestion_queue.py`, the two helper modules, the built-in's `tests/test_windows_support.py` | `tests/`, same names | Module paths are `backend.*`. Registration goes through `tests/harness.py` (`mount`), which serves `register_routes(ctx)` and the two lifecycle hooks the way the gateway does on a test's own application. `tests/conftest.py` pins the data home and binds a level-37 context with the host's real `ScrubSDK`, `AuditSDK` and `AppLifecycleSDK`. Kiro Crew (one pinned public commit at App Kit level 35, `tests/requirements.txt`) is a test dependency, so the backend SDK's file helpers, the module loader, the manifest loader and the workflow validator are the real ones. The seams that drive live gateway services are stood in by `tests/host_seam_fakes.py`, each answering the way the seam does: `ctx.chat_slots` (with its AutoNudge view and the level-37 `update` contract), `ctx.auto_approve` (with `holds`), `ctx.turns` (an inert one-shot, so no test starts a model process) and the two declared host routes on a loopback test server (`FakeGateway`). Each also models a host without it. |
| `test_auto_research_campaign_contract.py` | same | The identity table names `backend._host` / `_fs` / `_compat` / `_json` as each collaborator's owner, plus a table proving the file and clock helpers are the backend SDK's own objects; the route table is the record list (no HEAD twins, plus `GET /models`); registration and the lifecycle hooks are tested as hooks; the log name is the app's. The names the facade no longer carries (`LLMPool`, the artifact store, the stop-reason constant) are pinned absent. |
| `test_auto_research_facade.py` | same | The layering checks resolve relative imports first; the create-patch scan covers `tests/`. Dropped: `test_the_mirrored_owner_ratchet_sees_the_facade`, which imports a Kiro Crew repository-wide ratchet module. |
| `test_auto_research_onloop_db.py` | same | The coroutine inventory names the hooks instead of `_start_watchdog` / `_stop_watchdog`; the guard is the app's own class. |
| `test_auto_research_handlers_coverage_campaign_routes.py`, `test_auto_research_http.py` | same | The exports go to `FakeGateway`: the upload's field, file name, cookie and scrubbed content, `429`, the recorded source id, the artifact create's `source_path` dedup and the list's filter. |
| `test_auto_research.py` | same | The grill's fake pool answers through `ctx.turns.run_oneshot`. |
| `test_auto_research_worker_loop.py` | same | Launch, title, model pin, grant and stop through the seam fakes, with each refusal. Dropped: the disable-suspension cases (the gateway stops an app's loops on a disable) and the research agent's install cases (Kiro Crew's own agent materialization, gap 3, tested in Kiro Crew). |
| `test_windows_support.py` | same | The manifest is validated by the gateway's typed loader from the repository root; the built-in discovery assertion is gone. |
| `test_auto_research_db_location.py` (KiroCrew #32650) | same | Paths come from the bound context's `data_dir`. Dropped: the swap-refusal case (KiroCrew #36321; the adoption swap is Kiro Crew's) and the startup-hook case (this copy's hooks run only while enabled; the first open copies instead, which a case of its own pins). |
| Research Lab cases of `test/test_artifacts_store_off_loop.py`, `test/test_owner_only_files.py` | `tests/test_artifacts_store_off_loop.py`, `tests/test_owner_only_files.py` | The export's own file work (the report file) runs off the loop and the store is never opened in the app's process. The owner-only cases run against the backend SDK's helpers, and a gateway without them creates nothing. |
| (none) | `tests/test_host_seams.py`, `tests/test_no_host_imports.py`, `tests/test_manifest_contract.py` | Every fail-closed path above, the capability report, the SDK level check, the lifecycle switch, the worker's seams and their refusals, the grant, the stopped-loop provider through the registry core hands it, `on_shutdown`, `GET /models`, the app token's cookie; only `_host.py` reaches `kiro_crew`, naming the backend SDK alone, and nothing reads the dashboard state's or a slot's private attributes; manifest parity (the version a release at or after the built-in's), the bundle's imports, the hooks loading through the gateway's module loader, no hardcoded model id, an adoptable tree. |
| `website/src/apps/auto-research/*.test.tsx`, `website/src/test/ResearchLabPage*.test.tsx` | `ui/tests/` | Run by vitest with stand-ins for the host SDK (`ui/tests/stubs/`), no Redux store or router. The select cases drive the host `Select` stand-in (a native `<select>`) instead of the dashboard's Radix picker. |
| `website/src/test/grillTreeModelCov80.test.ts` | `ui/tests/grillTreeModel.test.ts` | The 19 reducer and selector cases, unchanged but for the import path (`ui/src/grillTreeModel.ts` is byte-identical to the built-in's). |
| `website/src/apps/auto-research/{GrillTree.ariaExpanded,GrillTree.expandFocus,GrillTree.clarifierLines,ResearchLabPage.reportToggle,ResearchLabPage.busyFocus}.test.tsx`, `stateLabelKeys.test.ts` | `ui/tests/`, same names | Import paths; the label-key check reads this app's catalogs. The interface-language cases of `ResearchLabPageCoverage.test.tsx` switch the stand-in SDK's locale (`stubLocale`) instead of `i18next`, and the reordered-translation case of `GrillTree.clarifierLines` reads a stand-in `de` catalog. |
| (none) | `ui/tests/externalSeams.test.tsx` | Catalog coverage (a plural key carries the forms its locale names, so key sets are compared with the form stripped) and fallback, the scoped transport and its error mapping, the model list, the stream path, the clipboard fallback, the older-host `Select`. |

Core tests that use `auto-research` only as a sample app name or slot key
(governance, autonudge, slot sync, token auth and the others listed in
Kiro Crew's own inventory) stay in Kiro Crew with a neutral fixture.

## Wheel-copy changes since the snapshot

Every commit on KiroCrew `main` between `4bb268b4e9` and `b81cf5a3ac` that
touched the built-in's backend, page, strings or tests, and where it landed here:

| KiroCrew | Change | Here |
|---|---|---|
| #28167 | black-format `workflow_template.py` | `backend/workflow_template.py` |
| #28229 | test helper: the autonudge default through core's `_floor_monkeypatch` | not ported: that fixture is Kiro Crew's test floor; the helper keeps `monkeypatch` |
| #28567 | an emergent proposal with an odd priority no longer fails the round; the file is consumed only once the queue is saved | `campaign/exploration.py`, `subquestion_queue.py`, their tests |
| #28319 | watchdog test: removal order, bounded awaits, TTL clock | `tests/test_auto_research_watchdog.py` |
| #28676 | counts and labels translated inside catalog strings (`cycles_count`, `estimate`, `findings_tally`, `suggested_from_sub_questions`) | `ui/src/ResearchLabPage.tsx`, `ui/i18n/*.json`, `ui/tests/ResearchLabPageCoverage.test.tsx` |
| #28338 | core asks the `stopped_loop_tombstone` seam; page tests moved beside the page | `backend/seams.py` (gap 2), `ui/tests/stateLabelKeys.test.ts` |
| #29024 | shorter comments in `lifecycle.py` / `watchdog.py` | same files |
| #29224 | tests pin UTF-8 on text reads and writes | the three test files |
| #28529 | `save_queue` through `atomic_write` | `backend/subquestion_queue.py`, `_fs.atomic_write` |
| #30864 | trust expiry and disable clear the cached approval policy too | `campaign/watchdog.py`, two tests; since `0.1.3` the grant is `ctx.auto_approve`'s, which the gateway ends itself |
| #31028 | the grill tree's collapse chevron reports `aria-expanded` | `ui/src/GrillTree.tsx`, `ui/tests/GrillTree.ariaExpanded.test.tsx` |
| #32046 | the report toggle is a disclosure (`aria-expanded`, `aria-controls`) | `ui/src/ResearchLabPage.tsx`, `ui/tests/ResearchLabPage.reportToggle.test.tsx` |
| #32650 | the campaigns database lives in `data/` | `campaign/storage.py`, `tests/test_auto_research_db_location.py` (gap 1) |
| #32774 | the execution-mode cards are a radio group | `ui/src/ResearchLabPage.tsx`, `ui/src/RadioChipGroup.tsx`, the wizard tests |
| #32528 | an import-budget deferral records why the source is pending | `campaign/publication.py`; since `0.1.3` the upload route refuses a spent budget with `429` and adds no source |
| #28661 | report exports are serialized per campaign, so one campaign gets one artifact | `campaign/publication.py`, `handlers.py`, its test |
| #32992 | the grill tree's Expand keeps focus while it runs | `ui/src/GrillTree.tsx`, `ui/tests/GrillTree.expandFocus.test.tsx` |
| #29683 | a campaign created but never started offers Start, blocked while another campaign is active, and says "Not started yet." | `ui/src/ResearchLabPage.tsx`, `ui/i18n/*.json` (`not_started_yet`), `ui/tests/ResearchLabPageCoverage.test.tsx` (the test's dashboard query client is a `QueryClient` with the same `staleTime: Infinity`) |
| #28544 | a verified finding, the cycle cap or stagnation ends the run through the same settlement as the idle path, so the worker loop stops | `campaign/agent_mode.py`, `campaign/watchdog.py` (the 24 h release goes through `ctx.auto_approve` since `0.1.3`), `tests/test_auto_research_watchdog.py` |
| #34815 | a person's revoke of the worker's trust parks the campaign instead of being granted back | `campaign/agent_mode.py` (`grant_worker_trust`, `worker_trust_revoked`, `release_worker_trust`), `campaign/watchdog.py`, `tests/test_auto_research_handlers_coverage.py` |
| #30734 | export and add-to-knowledge failures are dismissible notices beside their buttons, not native alerts | `ui/src/ResearchLabPage.tsx`, `ui/tests/ResearchLabPageCoverage.test.tsx` |
| #35029 | a worker grant also stores `approval_policy="auto"` on the slot's session | `campaign/agent_mode.py`; since `0.1.3` the grant is the scoped `ctx.auto_approve` one, which the approval path re-checks itself, so the app stores no policy |
| #31863 | redaction fixtures use a synthetic GitHub token of the real shape, since the redactor keeps an AWS key ID visible as an identifier | `tests/test_auto_research.py`, `tests/test_auto_research_watchdog.py`, `tests/synthetic_credentials_helpers.py` (the host's `kiro_crew.testing.synthetic_credentials` when it has one, else the same construction, since the pinned test host predates it) |
| #32503 | a malformed body answers 400 with `code: "invalid_json"` and a non-object body with `code: "body_not_object"`, the messages unchanged | `backend/handlers.py` (`_read_json_body`), `tests/test_auto_research_http.py` |
| #36321 | the adoption swap holds a record with `campaigns.db` beside `app.json`; the test that refused the pin row is replaced by the swap's own | not ported: the swap is Kiro Crew's (gap 1) |
| #29423 | the host's structured credential detectors are on, and they keep an AWS key ID visible as an identifier, so the redaction fixtures of the HTTP tests use a synthetic GitHub token | `tests/test_auto_research_http.py` (the backend reaches the host's redactor through `ctx.scrub`, so it needs no change) |

## What Kiro Crew keeps doing

The release that adds adoption still ships the built-in. A user's built-in
record moves onto this repository at the commit Kiro Crew pins, on the restart
after the tree is fetched and verified; a record that cannot move keeps running
the built-in copy, unchanged. For this app the pin also needs the Kiro Crew
side of gap 1 (kirodotdev/KiroCrew#36321, the swap's refusal of an old
`campaigns.db` beside `app.json`), which is on Kiro Crew `main`.

## Release handoff: one commit for both pins

The adoption pin and the catalog row must name the same commit, and that
commit must be the ported tree.

1. Call the full 40-hex SHA of this repository's `main` `C`
   (`git rev-parse HEAD`).
2. In the Kiro Crew release PR that adds adoption, once the Kiro Crew side of
   gap 1 has landed, run
   `python3 scripts/adoption_pin.py compute <this URL> C` and add the row it
   prints (commit, `treeSha256`, `archiveSha256`, `legacyNav`) to
   `src/kiro_crew/apps/adoption-pins.json`; then
   `python3 scripts/adoption_pin.py verify`. Until that row exists the release
   adopts nothing, and the catalog row must not switch.
3. The KiroCrewApps row for `auto-research` switches to `"type": "git"`, this
   URL, `"ref": "C"`. Never a branch name or a placeholder.
4. Check that both files name the same `C`, and that GitHub serves it: in a
   fresh clone, `git fetch origin C` succeeds and `git cat-file -t C` prints
   `commit`.
5. The catalog PR stays a draft, labelled hold-for-release, until the Kiro Crew
   release that ships adoption and the App Kit level-1 seams is published.

From `0.1.3` the pin row needs `--min-sdk-level 37` (the AutoNudge view's
`update` and the grant handle's `holds`, kirodotdev/KiroCrew#45836) and
`legacySlotKeyPrefixes: ["research-"]`, so campaigns whose workers the built-in
opened keep reaching them.
