# Codex Hub Android

Installed Android client for the private Codex Hub.

Current source is **0.4.0 / code 31**. The launcher opens a dedicated native instant
chat. Its composer uses the account model preset and can switch models in place.
Project chats, shared attachments, and task notifications keep their own destinations.
Instant chat needs Hub 2.14.0 or later; project features use JSON API 1 plus the project
settings/model-services and mobile task-cancellation endpoints.
The launcher, notification, share and Open With entry points use
NativeHubActivity. Chat, projects, agents, tasks and toolbox are Android Views
with in-process navigation. Screens never load Hub HTML, and no route uses the
old WebView Activity as fallback. The former Activity is not registered.

Settings is an installed native screen, reachable from the header and Toolbox.
Connection settings, account actions, reduced motion, model services and model
assignments stay in native views. Ollama, LM Studio and compatible API services
are tied to an execution computer; loopback addresses refer to that computer.
The model picker uses its reported capabilities and saves an agent policy for
future tasks; existing task/model snapshots remain unchanged. Model credentials
are write-only fields, never stored in Android preferences or cached responses.

Navigation uses a bounded native back stack, retaining the exact project,
conversation and task when leaving Settings. Repeated selection does not stack
duplicate pages. Route and motion preferences survive process recreation, while
list refreshes retain scroll position. Page animation respects system animation
settings and the local reduced-motion choice. Cached execution data is not shown
as a live connection. Stop requests distinguish delivery from execution shutdown,
including a separate uncertain state when a response is lost.
Chat and task detail also consume the server's quiet-progress flag: a still-valid
execution contact with no recent public report shows “执行电脑仍在线，暂未收到新进度”.
Offline or expired contact takes precedence over this cached flag. Contact alone
does not claim the model is thinking or that execution has stopped.

Native login uses the JSON session API. An existing WebView cookie can be
imported once without opening a WebView; subsequent login/logout uses a private
native cookie jar. Account/session and route generations fence late callbacks.

Recent data is stored in bounded individual atomic JSON files on a background
worker. Cache scopes include endpoint, user and login session. Drafts and
immutable outgoing envelopes remain separate from evictable data. The outgoing
envelope is durably committed before POST; recovery only reads receipts.
Explicit retry reuses its original key, text and attachments. Loaded history is
merged with refreshed messages by ID, and never replaced by only the latest page.

Native file picking and system sharing copy permitted files into private durable
storage. Horizontal attachment chips keep the keyboard layout compact. Shares
never send automatically. ImageView displays previews; authenticated files save
through MediaStore/system Save without HTML or an external browser.
Confirmed sends remove only their own unreferenced private attachment copies.

Toolbox devices, project files, client downloads and feedback are native pages.
Cached data is identified by the connection banner; stale execution contact is
shown as waiting for verification rather than green/live.

Debug QA alone permits an explicit loopback fixture endpoint. Release resources
allow HTTPS only. Version 0.3.0 validation and emulator evidence are recorded in
`T:/PrivateServer/output/hub-settings-motion-20261117/android`. This includes a
headless Android 11 emulator with isolated synthetic data; no physical phone
acceptance is claimed. Private distribution retains the existing debug signing
certificate while using the release build type (`DEBUG=false`).

## Historical WebView releases (superseded)

The following notes describe 0.1.x only.

Current release: `v0.1.27` (`versionCode 28`), requiring Hub UI 2.11.0 or newer.

v0.1.27 restores addresses with fresh GET requests rather than serialized WebView
pages or history snapshots. The native back stack keeps conversation navigation
without resubmitting POSTs. Legitimate archive/maintenance routes remain available.
Older UI responses show the native retry screen instead of legacy CSS overlays.

The recovery screen reads the last 30 sent messages from the current conversation,
including user and agent replies. This is bounded plain text, labelled with save
time and **not live**. It is tied to server, session digest, user, project and room,
expires after seven days, and clears on login/logout or server change. No cookie
values, draft fields or attachment bytes are copied. Account/navigation changes
fence capture and presentation callbacks.

Native actions use AndroidX WebKit's message listener with an exact trusted origin,
main-frame identity and a per-page nonce. No JavaScriptInterface is registered.
Unsupported WebViews keep browser capabilities without an unsafe bridge fallback.
The shared web UI still owns drafts, uploads and message delivery. Changing servers
cannot silently delete an outstanding native import queue.

v0.1.26 addresses stale UI after changing networks. Native network changes and
foreground resume now wake the shared workspace's release/connection check even
when the main page never failed. A fresh native GET recovery bypasses the HTTP
cache until HTML commits, then content-addressed resources use normal caching.
Cookies, IndexedDB drafts, queued sends and imported files are retained.
The modern workspace never receives legacy Android CSS or the legacy UI adapter.
An idle old workspace can migrate only after a fresh same-account/same-conversation
response; draft text, selected/saved files, or a queued/uncertain send keep the page
open with an update notice. Recovery performs no POST and never repeats a task.

v0.1.25 supports the current Hub workspace and `/projects/{slug}/conversations/{id}`
addresses. The native attachment picker and cold-start restoration now recognize
those chats. Back closes the current image, modal, sidebar or task detail before
navigating away. The shared web workspace owns drafts, keyboard layout and live
updates, avoiding a second competing mobile draft store.

Authenticated result downloads now stream inside the app without opening an
external browser or replacing the conversation. Android 10+ saves to
**Downloads / Codex Hub** with MediaStore; Android 6–9 opens the system Save picker.
Downloads preserve Hub cookies only for same-Hub file routes, validate redirects,
reject login HTML and truncated transfers, and bound actual transfer bytes to
1 GiB. Failed transfers remove only their own temporary output. API 23–28 allows
one transfer/save at a time so a second download cannot displace the Save picker.

Imported attachment cleanup is tied to the exact confirmed send request and its
import IDs. If attachment B is added while message A is finishing, A's delayed
receipt cannot delete B. Unknown/restored receipts retain imported files instead
of deleting an unrelated batch. Cancellation and failure keep unsent imports.

2026-10-30 validation: native APK compilation, matching previous debug certificate,
23 attachment/navigation/download boundary tests and 17 legacy mobile/browser
tests. This is an upgrade-compatible **debug-signed private APK**, not a Play Store
release. No Android device was attached for installation or native MediaStore /
WeChat validation; those device checks remain required. The iOS source and its
separate signing/build state are documented in `../ios/README.md`.

v0.1.24 adds explicit attachment sources and WeChat file handoff. In a project,
tap the attachment button to choose phone files, another app, or the WeChat
instructions. Android cannot enumerate WeChat's private chat-file directory.
Open and download the file in WeChat, then choose **其他应用打开 / 分享 → Codex Hub**.
In Hub, open the intended project and tap **附件 → 微信 / 其他应用待导入**. The
normal attachment tray appears; review it and tap Send yourself. A received share
never sends a message, uploads a file, changes projects, or replaces draft text.
If a WeChat version does not expose a readable share, save the file to the phone's
Downloads folder and use **手机文件**. The app also fixes scrolling on Downloads
and other full-page destinations reached from More.

Only user-granted `content://` files are accepted, including single-file and
multi-file shares and content-based Open With. File/network URLs, this app's own
provider URLs, and missing read grants are rejected. Sharing copies files into
the app's private cache in a background worker: at most 10 retained imports,
50 MiB per file, and 100 MiB total cache. Limits use actual streamed bytes even
when provider size metadata is absent or false. Unreadable/oversized files are
reported without attaching them; successfully copied files remain available.
Names, MIME types, and exact copied lengths are exposed through a non-exported,
read-only provider. No broad storage or media permission is requested.

Canceling the source picker leaves the import queue intact. **清空待导入** deletes
only that queue. Successfully sent composer attachments release their imported
copies; unsuccessful sends retain them. Activity recreation retains saved queue
handles; navigation/reload returns unsent copies to the source queue so they can
be selected again. Ordinary exit and the next cold launch remove unused cache files. Pending
imports are temporary and are not a durable file backup. Sign in and explicitly
choose the destination project's file input before importing them. This release
has native compilation and automated boundary checks; WeChat's actual Open With
menu and sharing behavior still require validation on the user's Android device.

v0.1.23 aligns the bundled Android shell with the refreshed Hub website: warm
neutral surfaces, restrained borders, yellow primary actions, and more readable
chat text. The drawer, bottom navigation, More cards, native connection recovery
panel, and system-bar backgrounds now share the same palette. Composer controls
keep 48 dp touch targets while fitting narrow phones, and login fields use 16 px
text. Native navigation remains independent of the website's overflow menu.

The APK still uses the existing application id and signing certificate, so it
can upgrade the existing installation without clearing its private local drafts.
The build script now rejects failed builds before copying an APK into `dist`.

v0.1.22 adds a persistent three-destination bottom navigation for chat,
projects, and more. The project drawer now has a modal scrim and focus return,
the More page uses larger two-column feature cards, and primary touch targets
are at least 48 dp. Chat text, controls, and status feedback have also been
adjusted for phone readability and more native press behavior.

The App now shows online/offline state in the project header, keeps offline
submissions in the private local draft instead of attempting an uncertain send,
and turns send progress and errors into visible, temporary feedback above the
composer. Main-frame failures use a centered native recovery card with bounded
automatic retry, manual reconnect, accessibility announcements, and explicit
draft-safety guidance.

v0.1.21 fixed the first five pages in the Android "更多功能" menu so the
embedded tool container is visible and interactive after switching away from
chat. It also restores the missing task page entry when the shared template
already provides the `tasks` id.

It also prioritizes the foreground WebView renderer, defers text-to-speech and
notification permission work until after the chat begins loading, and adds a
native connection recovery bar with bounded automatic retries. Active Android
chats now receive small incremental message updates about every 1.2 seconds;
the full project page is reconciled once per minute instead of every 10 seconds.

The project chat header stays compact and now includes a small connection-state
chip. Project Memory remains available inside the drawer alongside shortcuts for
creating a project and managing project members. Chat, Projects, and More are
always reachable from the bottom navigation; secondary tools also keep a visible
Return to Chat button.

The v0.1.20 composer reads only the files explicitly granted by Android's system
picker, generates small previews off the UI thread with native APIs, and passes
those previews back to the composer. Draft text and the last project location are
stored in the App's private local data so interrupted input survives and cold
starts can return directly to the current chat. Project chat history and sent
attachments remain server-backed and are not copied into the App's private data.

Security defaults: HTTPS-only traffic, no mixed content, no third-party cookies,
no filesystem access, Safe Browsing enabled, and no app-data backup or
device-transfer export. Content-provider access is enabled only so WebView can
read the `content://` grants the user explicitly selects in Android's picker.

Hub:

```text
https://203.0.113.10/hub/
```

Stable Android download:

```text
https://203.0.113.10/hub/downloads/android
```

Open `更多` from the bottom navigation and choose `下载更新`. It uses the same
card navigation as the other project tools. The App does not place a floating
native button over the project title.

Voice interaction is handled directly on the device: `说` converts speech to editable text, and `听` reads device replies aloud. Raw microphone audio is not uploaded to Hub. Sending always requires an explicit user confirmation through the normal Send button.

On a project chat, tap the drawer button or swipe right from the left edge to reveal the project drawer. The compact header keeps only the project name and APK version beside the drawer button. The drawer exposes `项目记忆`, `新建项目`, `管理项目成员`, and `更多功能` around the project list. Project members can contain writable devices plus named roles bound to those devices, with an independently selected primary device.

The app also runs a silent, low-importance foreground notification connection while signed in. New device replies produce audible, vibrating Android notifications when the app is in the background. Android 13+ users must allow notification permission; the app explains when that permission is denied. The v0.1.15 message channel intentionally uses a new channel id so upgrades do not inherit the old silent channel.

Build:

```powershell
codex-hub/android/build-apk.ps1
```

Versioned APK output (override with `-OutputDirectory` if needed):

```text
E:\Downloads\PrivateServer\YYYYMMDD_Android-0.3.0\CodexHub-v0.3.0-release.apk
```
