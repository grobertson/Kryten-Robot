## Kryten-Robot Survey Report

### 1. What It Is

**Kryten-Robot** (v1.11.0) is the core CyTube-to-NATS bridge connector. It connects to CyTube via Socket.IO, authenticates, joins channels, and publishes all CyTube events to NATS subjects for consumption by downstream microservices (economy, webqueue, etc.). It also handles state persistence, command forwarding, and service lifecycle management.

It is the **central hub** of the Kryten ecosystem — all services that need CyTube data depend on it being running and publishing events.

### 2. File Size Analysis (Maintenance Concern)

| File | Size | % of Codebase | Notes |
|------|------|-------------|-------|
| `__main__.py` | **49 KB** | 13% | Massive orchestrator — single file does everything |
| `cytube_event_sender.py` | **49 KB** | 13% | Sends commands to CyTube via the bridge |
| `robot_command_handler.py` | **42 KB** | 11% | Handles NATS commands (system.ping, health, stats, etc.) |
| `state_manager.py` | **35 KB** | 9% | Persists channel state to NATS KV |
| `cytube_connector.py` | **33 KB** | 9% | CyTube connection lifecycle |
| `state_query_handler.py` | **31 KB** | 8% | Handles state queries via NATS |
| `socket_io.py` | **29 KB** | 8% | Custom Socket.IO implementation |
| **Top 6 files** | **239 KB** | **63%** | Six files account for nearly two-thirds of the codebase |

**Total**: 26 source files, ~380 KB

### 3. Key Findings

#### A. `ShutdownHandler` (shutdown_handler.py, 382 lines, 14 KB) — **DEAD CODE**
`ShutdownHandler` is defined, has a full implementation (state machine, timeouts, metrics), and is exported in `__init__.py` and `__all__`. However, **no module in the entire source tree uses it**. `__main__.py` handles shutdown inline (lines 832-970) with its own manual sequence of stop/cleanup calls. The `ShutdownHandler` class is unused dead code.

**Recommendation**: Remove `shutdown_handler.py` entirely, or refactor `__main__.py` to use it.

#### B. `__main__.py` (49 KB, 1,151 lines) — **OVERSIZED ORCHESTRATOR**
The main entry point handles: config loading, signal handling, NATS connection, CyTube connection, state manager setup, event publisher startup, command subscriber setup, health monitor startup, robot command handler, user level queries, reconnect logic with exponential backoff, watchdog management, and a detailed shutdown sequence. All of this is in a single function with nested closures and inline lambdas.

**Recommendation**: Split into:
- `orchestrator.py` — Main `KrytenApplication` class with start/stop lifecycle and component wiring
- `reconnect.py` — Reconnect logic with exponential backoff (extracted from nested `attempt_reconnect` closure)
- `state_callbacks.py` — The state event callback handler (extracted from the large inline lambda block)

#### C. `cytube_event_sender.py` (49 KB) — **DUPLICATES KRyTEN-PY CLIENT COMMANDS**
This file implements `CytubeEventSender` which sends CyTube commands via the bridge socket (chat, PM, playlist operations, moderation, admin functions, polls, library). It duplicates the same command set that `kryten-py`'s `KrytenClient` and `MockKrytenClient` implement — but at a lower level, emitting commands directly through the CyTube WebSocket rather than via NATS.

This creates **triple redundancy** for command implementations:
1. `kryten-py/src/kryten/client.py` — send via NATS commands
2. `kryten-py/src/kryten/mock.py` — mock recording
3. `Kryten-Robot/kryten/cytube_event_sender.py` — send via CyTube socket

#### D. `subject_builder.py` (315 lines) — **DUPLICATED MODULE**
Both `Kryten-Robot/kryten/subject_builder.py` and `kryten-py/src/kryten/subject_builder.py` have identical functionality (building NATS subjects, normalizing tokens, parsing subjects). The Kryten-Robot version is the original; kryten-py copied it. This means subject-building logic is maintained in two places.

**Recommendation**: Consolidate into `kryten-py` and have Kryten-Robot depend on it, or vice versa. At minimum document which is canonical.

#### E. `stats_tracker.py` (3.5 KB) — **QUESTIONABLE USAGE**
`StatsTracker` is imported in `event_publisher.py` (line 17) and used for tracking event publishing stats. However, `event_publisher.py` also has its own `_messages_published`, `_messages_failed` counters (lines 31-40). There may be overlap.

#### F. `connection_watchdog.py` (6.6 KB, 172 lines) vs `health_monitor.py` (16.9 KB, 424 lines)
Both modules monitor connection health. The watchdog tracks event timeouts (2 minutes without events = reconnect). The health monitor exposes HTTP endpoints for `/health` and `/metrics`. These are complementary but there's some overlap in the metrics tracking.

#### G. `lifecycle_events.py` (10.5 KB) — **DUPLICATED FROM KRyTEN-PY**
Kryten-Robot has its own `LifecycleEventPublisher` (in `kryten/lifecycle_events.py`) that publishes startup/shutdown/heartbeat events to NATS. `kryten-py` also has a `LifecycleEventPublisher` (in `src/kryten/lifecycle_events.py`) that does the same thing but also handles service discovery and group restart. These are similar but not identical — the kryten-py version is more feature-rich.

#### H. `service_registry.py` (16.6 KB) — **TRACKS OTHER SERVICES BUT ISN'T USED BY THEM**
`ServiceRegistry` subscribes to lifecycle events from other services and tracks their heartbeat/startup/shutdown status. However, none of the other workspaces (`kryten-webqueue`, `kryten-economy`) use this registry — it's a one-way monitoring tool from Robot's perspective.

### 4. Cross-Workspace Relationships

| Workspace | Depends on Kryten-Robot? | How |
|-----------|-------------------------|-----|
| kryten-py | **No** | Independent library |
| kryten-api-gate | **Indirectly** | Consumes state from NATS KV that Robot manages |
| kryten-webqueue | **Indirectly** | Consumes state from NATS KV managed by Robot |
| kryten-economy | **Indirectly** | Consumes user presence events from NATS published by Robot |
| kryten-cli | **No** | CLI tool, not a service |

Kryten-Robot is the **upstream data source** for all other services — it's the bridge that connects CyTube to the NATS message bus. No service imports from it as a Python library.

### 5. Summary of Recommendations

| Priority | Recommendation | Effort | Impact |
|----------|---------------|--------|--------|
| **High** | Remove `shutdown_handler.py` (14 KB dead code) or refactor `__main__.py` to use it | 0.5 day | Remove unused 382-line module |
| **High** | Split `__main__.py` (49 KB) into orchestrator + reconnect + state_callbacks | 1 day | Major — reduces the 1,151-line file to manageable chunks |
| **Medium** | Consolidate duplicate `subject_builder.py` between Kryten-Robot and kryten-py | 0.5 day | Remove maintenance burden of dual copies |
| **Medium** | Consolidate duplicate `lifecycle_events.py` between Kryten-Robot and kryten-py | 0.5 day | Use the more feature-rich kryten-py version |
| **Medium** | Investigate `stats_tracker.py` / `event_publisher.py` counter overlap | 0.5 day | Eliminate redundant tracking |
| **Low** | Document that `service_registry.py` is a Robot-internal monitoring tool (not for cross-service use) | 15 min | Clarity |
| **Low** | Review if `cytube_event_sender.py` commands need to stay in sync with `kryten-py` client.py | 1 hour | Document sync dependency |

### 6. Overall Assessment

Kryten-Robot is the **most critical service** in the ecosystem — it's the bridge that connects CyTube to NATS, and all other services depend on it being operational. The codebase is well-structured at the module level (separated by responsibility), with clear separation between connector, publisher, state management, and command handling.

The most impactful issues are:
1. **`shutdown_handler.py` is entirely dead code** — a 382-line module that's never imported by anything
2. **`__main__.py` is overloaded** — at 49 KB / 1,151 lines, it handles orchestrator, reconnect logic, state callbacks, and shutdown manually
3. **Subject builder and lifecycle events are duplicated** between this project and `kryten-py`, creating a maintenance burden when changes are needed
4. **`cytube_event_sender.py` triplicates command logic** that exists in both `kryten-py/client.py` and `kryten-py/mock.py`

The code quality is good overall — well-documented modules with docstrings, consistent error handling patterns, and a clear architecture. The main improvements are removing dead code and consolidating duplicates.