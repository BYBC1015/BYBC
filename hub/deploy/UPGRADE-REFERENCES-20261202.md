# Hub 2.18: adopted reliability patterns

The December 2 upgrade reviewed nine actively maintained upstream projects. References describe mechanisms; no third-party framework was installed or copied into Hub. The implementation retains the existing Python service, local CLI workers and browser UI. Research validation is separate from product regression.

## Orchestration and learning

- [LangGraph](https://github.com/langchain-ai/langgraph), MIT: durable thread identity and resumable execution. Hub retains persistent agent identity and checks the original execution generation before recovery; a fresh conversation is not a fresh agent.
- [DBOS Python](https://github.com/dbos-inc/dbos-transact-py), MIT, and [Temporal Python](https://github.com/temporalio/sdk-python), MIT: durable outcomes and explicit retry boundaries. Hub keeps the original request key, execution receipt and result identity. A timeout is not evidence that a paid request or local tool did not execute.
- [Pydantic AI](https://github.com/pydantic/pydantic-ai), MIT: structured model capabilities and bounded policies. Hub selects from the actually reported CLI catalog, checks execution route compatibility, and does not repeat an unresolved planning call when cosmetic catalog information changes.
- [Letta Code](https://github.com/letta-ai/letta-code), Apache-2.0: persistent identity and scoped memory. Hub now retires a superseded task outcome on reopening, preserves revision history, deduplicates equivalent lessons, reserves context for a relevant accepted outcome, and bounds tentative observations. Accepted means the source task reached done; it is not independent proof that a test passed and cannot override current requirements.

## Chat recovery and mobile behavior

- [Open WebUI](https://github.com/open-webui/open-webui) and [LibreChat](https://github.com/LibreChat-AI/LibreChat): separate generation, persisted result and the page's subscription. Hub resumes by reading the existing request, keeps rooms isolated, and rotates result delivery past failed or corrupt local records. No automatic new generation is added for a lost response.
- [assistant-ui](https://github.com/assistant-ui/assistant-ui), MIT: per-thread UI state and independent attachment states. Hub guards attachment callbacks by operation generation and synchronizes cached-room preset state without replacing drafts or changing submitted request identities.
- [LobeHub](https://github.com/lobehub/lobehub): mobile input and context budgeting patterns. Existing mobile keyboard, narrow-screen and bounded-history checks are retained. This release does not add a model call merely to summarize history or repeatedly reflect on every message.

Open WebUI and LobeHub have project-specific licensing conditions; this review did not treat their current licenses as blanket permission to redistribute code. Any future reuse must re-check the exact source revision and license.

## Recovery acceptance matrix

| Failure | Required behavior |
| --- | --- |
| Start acknowledgement is lost | Reconcile the original generation; do not launch a second process. |
| A device temporarily loses contact | A matching live executor may renew its original generation; expiry alone never transfers execution. |
| Parent process stops but child exit is unknown | Retain the receipt for reconciliation; do not acknowledge a confirmed stop or grant a new execution. |
| The user explicitly reopens confirmed completed/stopped work | Archive the prior local receipt; allow one new generation after the version advances. |
| Result acknowledgement is lost | Retry delivery of the persisted result; no model regeneration. |
| A model is explicitly rejected before any work | Only use configured, verified fallback policy after checking recorded side effects. |
| Another room returns while the user is typing | Update only the matching room/request; retain the current draft and attachments. |
| A result arrives after a delivery interruption | Read and reconcile the original request within a bounded recovery window. |

Future work identified by research includes background unread indicators, per-room reading anchors, explicit input-context summaries, and richer tool-readiness metadata. These are proposals, not features claimed by this release. Device heartbeats alone do not prove that MCP, a project directory, or a backup model is usable.
