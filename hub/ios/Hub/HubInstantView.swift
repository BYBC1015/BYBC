import SwiftUI

private struct InstantChoice: Codable, Identifiable {
    let id, label, provider: String
    let ready: Bool
    let viaDevice: Bool
    let deviceOnline: Bool?
}
private struct InstantTurn: Codable, Identifiable {
    let requestKey, question, answer, state, error, model, effort: String
    var id: String { requestKey }
}
private struct InstantResponse: Decodable { let turn: InstantTurn }
private struct InstantPage: Codable {
    let choices: [InstantChoice]
    let defaultChoice, defaultEffort: String
    let viewer: Int?
    let csrf: String?
    let room: String?
    let turns: [InstantTurn]?
}
private struct InstantEnvelope: Codable {
    let key, room, text, choice, effort: String
}
private struct InstantDraft: Codable {
    var text = "", room = "", choice = "", effort = "", preset = ""
    var pending: InstantEnvelope?
    var retry: InstantEnvelope?
}

@MainActor
private final class InstantConversation: ObservableObject {
    let session: HubSession
    private let user: Int
    private let identity: String
    private let draftKey: String
    private let cacheKey: String
    @Published var draft: InstantDraft { didSet { try? session.disk.save(draft, key: draftKey) } }
    @Published var choices: [InstantChoice] = []
    @Published var turns: [InstantTurn] = []
    @Published var note = ""
    @Published var ready = false
    @Published var sending = false
    private var csrf = ""
    private var loadRevision = 0
    init(_ session: HubSession) {
        self.session = session
        user = session.identity?.user.id ?? 0
        identity = session.accountScope
        draftKey = "user/\(user)/instant-draft"
        cacheKey = "\(user)/\(identity)/instant-turns"
        draft = session.disk.load(InstantDraft.self, key: draftKey) ?? InstantDraft()
        turns = session.disk.load(HubCached<[InstantTurn]>.self, key: cacheKey)?.read(session: identity) ?? []
    }
    private var current: Bool { session.identity?.user.id == user && session.accountScope == identity }
    var selected: InstantChoice? { choices.first { $0.id == draft.choice } }
    var label: String {
        guard let selected else { return "模型" }
        return selected.label + (selected.provider == "openai" ? " · " + draft.effort.capitalized : "")
    }
    private func adopt(_ page: InstantPage) {
        choices = page.choices
        let preset = page.defaultChoice + "/" + page.defaultEffort
        if draft.preset != preset || selected == nil {
            draft.choice = page.defaultChoice; draft.effort = page.defaultEffort; draft.preset = preset
        }
        if let token = page.csrf { csrf = token }
    }
    func load() async {
        guard current, !sending else { return }
        loadRevision += 1
        let revision = loadRevision
        let query = draft.room.isEmpty ? [] : [URLQueryItem(name: "room", value: draft.room)]
        do {
            let page: InstantPage = try await session.transport.get("api/instant-chat", query: query)
            guard !Task.isCancelled, revision == loadRevision, current, page.viewer == user else { return }
            adopt(page)
            if draft.room.isEmpty { draft.room = page.room ?? UUID().uuidString }
            turns = page.turns ?? []; ready = true; note = ""
            if let pending = draft.pending, let turn = turns.first(where: { $0.requestKey == pending.key }) {
                accept(turn)
            } else if draft.pending == nil, let running = turns.first(where: { $0.state == "running" }) {
                draft.pending = InstantEnvelope(key: running.id, room: draft.room, text: running.question, choice: running.model, effort: running.effort)
            }
            cache()
        } catch { if current && !Task.isCancelled && revision == loadRevision { ready = false; note = "暂时无法同步，草稿已保存在本机。" } }
    }
    private func cache() {
        try? session.disk.save(HubCached(session: identity, savedAt: Date(), value: turns), key: cacheKey)
    }
    private func accept(_ turn: InstantTurn) {
        if let index = turns.firstIndex(where: { $0.id == turn.id }) { turns[index] = turn } else { turns.append(turn) }
        if let pending = draft.pending, pending.key == turn.id {
            if pending.text == draft.text.trimmingCharacters(in: .whitespacesAndNewlines) { draft.text = "" }
            if turn.state != "running" { draft.pending = nil; draft.retry = nil; cache() }
        }
        note = turn.error
    }
    func send() async {
        let text = draft.text.trimmingCharacters(in: .whitespacesAndNewlines)
        guard current, ready, !sending, draft.pending == nil, !text.isEmpty else { return }
        guard selected?.ready == true else { note = "请先在预设中填写这个模型的 API 密钥。"; return }
        let strength = selected?.provider == "openai" ? draft.effort : ""
        let old = draft.retry
        let key = old?.text == text && old?.room == draft.room && old?.choice == draft.choice && old?.effort == strength ? old!.key : UUID().uuidString
        let packet = InstantEnvelope(key: key, room: draft.room, text: text, choice: draft.choice, effort: strength)
        var saved = draft; saved.pending = packet; saved.retry = nil
        do { try session.disk.save(saved, key: draftKey) } catch { note = "本机无法保存发送记录，请稍后重试。"; return }
        loadRevision += 1
        sending = true; draft = saved; note = "正在发送…"
        defer { sending = false }
        do {
            let response: InstantResponse = try await session.transport.post("api/instant-chat/turns", body: [
                "room":packet.room, "request_key":key, "choice":packet.choice, "effort":strength, "text":text
            ], csrf: csrf)
            if current { accept(response.turn) }
        } catch { if current { note = error.localizedDescription } }
    }
    func check(_ key: String) async -> Bool {
        guard current, !sending, draft.pending?.key == key else { return false }
        do {
            let response: InstantResponse? = try await session.transport.getIfPresent("api/instant-chat/turns/" + key)
            guard current, !Task.isCancelled, draft.pending?.key == key else { return false }
            if let response { accept(response.turn) }
            else {
                draft.retry = draft.pending; draft.pending = nil
                if note.isEmpty || note == "正在发送…" { note = "尚未收到这条消息，可以再次发送。" }
            }
            return true
        } catch {
            if current && !Task.isCancelled { note = "正在恢复连接，已保留发送记录。" }
            return false
        }
    }
    func savePreset(key: String) async -> Bool {
        guard current, ready, let selected else { return false }
        do {
            let result: InstantPage = try await session.transport.json("api/instant-chat/preferences", method: "PUT",
                body: ["choice":selected.id, "effort":draft.effort, "api_key":key], csrf: csrf)
            guard current else { return false }; adopt(result); note = "预设已保存。"; return true
        } catch { if current { note = error.localizedDescription }; return false }
    }
}

struct HubInstantView: View {
    @StateObject private var chat: InstantConversation
    @Environment(\.scenePhase) private var phase
    @FocusState private var typing: Bool
    @State private var settings = false
    @State private var key = ""
    let selected: Bool
    let networkRevision: Int
    init(session: HubSession, selected: Bool, networkRevision: Int) {
        _chat = StateObject(wrappedValue: InstantConversation(session))
        self.selected = selected
        self.networkRevision = networkRevision
    }
    private let efforts = ["low", "medium", "high", "xhigh", "max"]
    private var active: Bool { selected && phase == .active }
    private var watch: String { active && !chat.sending ? chat.draft.pending?.key ?? "" : "" }
    var body: some View {
        VStack(spacing: 8) {
            ScrollViewReader { proxy in
                ScrollView {
                    LazyVStack(alignment: .leading, spacing: 16) {
                        ForEach(chat.turns) { turn in
                            Text(turn.question).padding(12).background(.white.opacity(0.1), in: RoundedRectangle(cornerRadius: 16)).frame(maxWidth: .infinity, alignment: .trailing)
                            Text(turn.model).font(.caption.weight(.semibold)).foregroundStyle(.secondary)
                            Text(turn.answer.isEmpty && turn.state == "running" ? "正在回复…" : turn.answer).textSelection(.enabled)
                            if !turn.error.isEmpty { Text(turn.error).font(.footnote).foregroundStyle(.secondary) }
                        }
                        Color.clear.frame(height: 1).id("tail")
                    }.padding(.horizontal)
                }.scrollDismissesKeyboard(.interactively)
                    .overlay { if chat.turns.isEmpty { Text("想聊点什么？").font(.title2.weight(.semibold)).allowsHitTesting(false) } }
                    .onChange(of: chat.turns.last?.id) { _, _ in proxy.scrollTo("tail", anchor: .bottom) }
            }
            if !chat.note.isEmpty {
                HStack { Text(chat.note).font(.footnote); if !chat.ready { Button("重新连接") { Task { await chat.load() } } } }
            }
            VStack(alignment: .trailing, spacing: 4) {
                TextField("发消息…", text: $chat.draft.text, axis: .vertical).lineLimit(1...5).focused($typing)
                    .accessibilityIdentifier("instant.composer")
                HStack {
                    Menu(chat.label) {
                        ForEach(chat.choices) { item in Button(item.label) { chat.draft.choice = item.id } }
                        if chat.selected?.provider == "openai" {
                            Menu("思考强度") { ForEach(efforts, id: \.self) { effort in Button(effort.capitalized) { chat.draft.effort = effort } } }
                        }
                        Button("聊天预设") { key = ""; settings = true }
                    }.font(.subheadline).accessibilityIdentifier("instant.model")
                    Button { Task { await chat.send() } } label: { Image(systemName: "arrow.up.circle.fill").font(.title) }
                        .accessibilityLabel("发送即时消息").disabled(!chat.ready || chat.sending || chat.draft.pending != nil || chat.draft.text.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty)
                }
            }.padding(12).background(.white.opacity(0.07), in: RoundedRectangle(cornerRadius: 20)).padding(.horizontal, 10)
        }
        .navigationTitle("即时聊天").navigationBarTitleDisplayMode(.inline)
        .toolbar { ToolbarItemGroup(placement: .keyboard) { Spacer(); Button("收起键盘") { typing = false } } }
        .task(id: active ? networkRevision : -1) {
            guard active else { return }
            var delay = 2
            while !Task.isCancelled {
                await chat.load()
                if chat.ready { return }
                do { try await Task.sleep(for: .seconds(delay)) } catch { return }
                delay = min(delay * 2, 30)
            }
        }
        .task(id: watch) {
            let key = watch
            guard !key.isEmpty else { return }
            var delay = 1
            while !Task.isCancelled && chat.draft.pending?.key == key {
                do { try await Task.sleep(for: .seconds(delay)) } catch { return }
                let received = await chat.check(key)
                delay = received ? 1 : min(delay * 2, 30)
            }
        }
        .sheet(isPresented: $settings, onDismiss: { key = "" }) {
            NavigationStack {
                Form {
                    Picker("默认模型", selection: $chat.draft.choice) { ForEach(chat.choices) { Text($0.label).tag($0.id) } }
                    if chat.selected?.provider == "openai" {
                        Picker("默认思考强度", selection: $chat.draft.effort) { ForEach(efforts, id: \.self) { Text($0.capitalized).tag($0) } }
                    }
                    SecureField("更换 API 密钥（可选）", text: $key).textInputAutocapitalization(.never).autocorrectionDisabled()
                    if !chat.note.isEmpty { Text(chat.note).font(.footnote) }
                    Button("保存预设") { Task { if await chat.savePreset(key: key) { settings = false } } }
                }.navigationTitle("即时聊天预设").navigationBarTitleDisplayMode(.inline)
                    .toolbar { Button("关闭") { settings = false } }
            }
        }
    }
}
