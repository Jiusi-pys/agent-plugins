import AppKit
import CryptoKit
import Darwin
import EventKit
import Foundation

let base = FileManager.default.homeDirectoryForCurrentUser
    .appendingPathComponent("Library/Application Support/WeChatReminderBridge")
let bridgeVersion = "0.3.0"
let pendingReceipt = base.appendingPathComponent("pending-receipt.json")
let attempts = base.appendingPathComponent("attempts")
let setupFlag = base.appendingPathComponent("enable-social-list")
let bindingDirectory = base.appendingPathComponent("social-binding")
let bindingFile = bindingDirectory.appendingPathComponent("list.json")
let socialTitle = "社交"

// Neither Apple IDs nor hashes of reminder contents leave this Mac.
struct ListBinding: Codable {
    let token: String
    let sourceID: String
    let listID: String
    let created: Bool
    let previousDefaultDigest: Data
}
struct LocalItem: Codable {
    let binding: String
    let itemID: String
    let dueMs: Int64
    let digest: Data
}
func digest(_ data: Data) -> Data {
    return Data(SHA256.hash(data:data))
}
func isICloud(_ list: EKCalendar) -> Bool {
    let source: EKSource? = list.source
    return source?.sourceType == .calDAV && source?.title.localizedCaseInsensitiveContains("iCloud") == true
}
func timestamp(_ date: Date?) -> Int64? {
    guard let date = date else { return nil }
    return Int64((date.timeIntervalSince1970 * 1000).rounded())
}
func itemDigest(_ item: EKReminder) throws -> Data {
    // Use the stored version as well as the visible fields, so edits not
    // exposed by EventKit also invalidate a bridge-owned reminder.
    let fields: [String?] = [
        item.calendarItemIdentifier, item.calendar.calendarIdentifier, item.title, item.notes,
        item.location, item.url?.absoluteString, String(item.priority), String(item.hasRecurrenceRules),
        String(item.isCompleted), item.startDateComponents?.date.map { String($0.timeIntervalSince1970) },
        item.dueDateComponents?.date.map { String($0.timeIntervalSince1970) },
        item.creationDate.map { String($0.timeIntervalSince1970) },
        item.lastModifiedDate.map { String($0.timeIntervalSince1970) }
    ]
    let alarmTimes = (item.alarms ?? []).map { alarm -> String? in
        alarm.absoluteDate.map { String($0.timeIntervalSince1970) }
    }
    return digest(try JSONEncoder().encode(fields + alarmTimes))
}
struct Settings: Decodable { let endpoint: String; let token: String; let anchor: Data }
struct Action: Decodable {
    let op: String
    let binding: String
    let origin_id: String
    let request_id: String
    let delivery: String
    let title: String
    let due_ms: Int64
    let expires_ms: Int64
}
struct Preview: Decodable {
    let mode: String
    let ready: Bool
    let reply: Int
    let task: Int
    let action: Action?
}
struct Receipt: Codable { let delivery: String; let result: String }
struct Acknowledgement: Decodable { let accepted: Bool }

func validID(_ value: String) -> Bool {
    return value.utf8.count == 32 && value.range(of:"^[0-9a-f]{32}$", options:.regularExpression) != nil
}

// Reuse the existing pair and CA, never put a secret in argv or follow redirects.
func exchange(_ s: Settings, path: String, headers: [String]) -> Data? {
    guard var url = URLComponents(string:s.endpoint), url.scheme == "https",
          url.host?.range(of:"^100[.](?:6[4-9]|[7-9][0-9]|1[01][0-9]|12[0-7])[.][0-9]{1,3}[.][0-9]{1,3}$",
                          options:.regularExpression) != nil,
          url.user == nil, url.password == nil, url.query == nil, url.fragment == nil,
          url.port == 18766, url.path == "/v1/preview",
          s.token.range(of:"^[A-Za-z0-9_-]{40,100}\\z",options:.regularExpression) != nil else { return nil }
    url.path = path
    guard let endpoint = url.string else { return nil }
    let ca = base.appendingPathComponent("anchor.pem")
    let pem = "-----BEGIN CERTIFICATE-----\n" +
        s.anchor.base64EncodedString(options:[.lineLength64Characters,.endLineWithLineFeed]) +
        "\n-----END CERTIFICATE-----\n"
    do {
        if (try? Data(contentsOf:ca)) != Data(pem.utf8) {
            try pem.write(to:ca, atomically:true, encoding:.utf8)
        }
        let process = Process(), input = Pipe(), output = Pipe()
        process.executableURL = URL(fileURLWithPath:"/usr/bin/curl")
        process.arguments = ["-q","--noproxy","*","--globoff","--proto","=https","--tlsv1.2",
            "--connect-timeout","5","--max-time","25","--fail","--silent","--max-filesize","8192",
            "--cacert",ca.path,"-A","eventkit-macos/"+bridgeVersion,"--request","POST","--header","@-","--url",endpoint]
        process.standardInput = input
        process.standardOutput = output
        process.standardError = FileHandle.nullDevice
        try process.run()
        let lines = ["Authorization: Bearer "+s.token, "X-EventKit-Version: "+bridgeVersion] + headers
        try input.fileHandleForWriting.write(contentsOf:Data((lines.joined(separator:"\n")+"\n").utf8))
        try input.fileHandleForWriting.close()
        let data = output.fileHandleForReading.readDataToEndOfFile()
        process.waitUntilExit()
        return process.terminationStatus == 0 && data.count <= 8192 ? data : nil
    } catch { return nil }
}

// A failed receipt may be resent. An EventKit save may never be repeated.
func flushReceipt(_ settings: Settings) -> Bool {
    if !FileManager.default.fileExists(atPath:pendingReceipt.path) { return true }
    guard let data = try? Data(contentsOf:pendingReceipt),
          let r = try? JSONDecoder().decode(Receipt.self, from:data), validID(r.delivery),
          ["created","completed","failed","expired","unknown"].contains(r.result),
          let answer = exchange(settings, path:"/v2/receipt",
             headers:["X-EventKit-Delivery: "+r.delivery, "X-EventKit-Result: "+r.result]),
          let ack = try? JSONDecoder().decode(Acknowledgement.self, from:answer), ack.accepted else { return false }
    do { try FileManager.default.removeItem(at:pendingReceipt); return true }
    catch { return false }
}

final class Bridge: NSObject, NSApplicationDelegate {
    let store = EKEventStore()
    var badge: NSStatusItem!
    var timer: Timer?
    var pending = false
    var checking = false
    var summary = "正在核对 Ubuntu 连接"
    var settings: Settings?
    var socialState = "not_checked"
    var createdList = false
    var defaultUnchanged = false
    var didReportSetup = false

    func applicationDidFinishLaunching(_ notification: Notification) {
        badge = NSStatusBar.system.statusItem(withLength:NSStatusItem.variableLength)
        badge.button?.image = NSImage(systemSymbolName:"checklist", accessibilityDescription:"微信跟进桥")
        badge.button?.toolTip = "微信跟进桥 · 单次确认"
        if let data = try? Data(contentsOf:base.appendingPathComponent("pair.json")) {
            settings = try? JSONDecoder().decode(Settings.self, from:data)
        }
        showMenu()
        if EKEventStore.authorizationStatus(for:.reminder) == .notDetermined {
            requestAccess()
        } else { report() }
    }
    @objc func requestAccess() {
        if pending { return }
        if EKEventStore.authorizationStatus(for:.reminder) == .denied {
            if let url = URL(string:"x-apple.systempreferences:com.apple.preference.security?Privacy_Reminders") {
                NSWorkspace.shared.open(url)
            }
            return
        }
        pending = true
        showMenu()
        NSApp.activate(ignoringOtherApps:true)
        store.requestFullAccessToReminders { [weak self] _, _ in
            DispatchQueue.main.async { self?.pending = false; self?.report() }
        }
    }
    func access() -> String {
        switch EKEventStore.authorizationStatus(for:.reminder) {
        case .fullAccess: return "full"
        case .denied: return "denied"
        case .restricted: return "restricted"
        case .notDetermined: return "waiting"
        default: return "other"
        }
    }
    // The system default is observed only for diagnostics. It is never the destination.
    func defaultDigest() -> Data? {
        guard let list = store.defaultCalendarForNewReminders() else { return nil }
        return digest(Data(list.calendarIdentifier.utf8))
    }
    func namedLists() -> [EKCalendar] {
        return store.calendars(for:.reminder).filter {
            $0.title.trimmingCharacters(in:.whitespacesAndNewlines) == socialTitle
        }
    }
    func prepareList() {
        let files = FileManager.default
        guard access() == "full", files.fileExists(atPath:setupFlag.path),
              !files.fileExists(atPath:bindingDirectory.path) else { return }
        guard let previousDefault = defaultDigest() else { socialState = "no_default_baseline"; return }
        let matches = namedLists()
        guard matches.count <= 1 else { socialState = "duplicate_name"; return }
        let list: EKCalendar
        let create = matches.isEmpty
        if let current = matches.first {
            guard current.title == socialTitle, isICloud(current), current.allowsContentModifications else {
                socialState = "not_writable_icloud"; return
            }
            list = current
        } else {
            // Require an unambiguous iCloud source already hosting writable reminders.
            let candidates = store.calendars(for:.reminder).filter { isICloud($0) && $0.allowsContentModifications }
            guard let candidate = candidates.first,
                  Set(candidates.map { $0.source.sourceIdentifier }).count == 1 else {
                socialState = "ambiguous_or_missing_icloud"; return
            }
            list = EKCalendar(for:.reminder, eventStore:store)
            list.title = socialTitle
            list.source = candidate.source
        }
        // Reserve before a possible write. An interrupted setup needs manual reconciliation.
        guard Darwin.mkdir(bindingDirectory.path, 0o700) == 0 else {
            socialState = "setup_reserved"; return
        }
        do {
            if create {
                guard namedLists().isEmpty else { socialState = "target_changed"; return }
                try store.saveCalendar(list, commit:true)
                createdList = true
            }
            defaultUnchanged = defaultDigest() == previousDefault
            let expected = list.calendarIdentifier
            let found = namedLists()
            guard defaultUnchanged, found.count == 1, let selected = found.first,
                  selected.calendarIdentifier == expected, selected.title == socialTitle,
                  isICloud(selected), selected.source.sourceIdentifier == list.source.sourceIdentifier,
                  selected.allowsContentModifications else { socialState = "setup_unverified"; return }
            let config = ListBinding(token:UUID().uuidString.replacingOccurrences(of:"-",with:"").lowercased(),
                sourceID:selected.source.sourceIdentifier, listID:selected.calendarIdentifier,
                created:create, previousDefaultDigest:previousDefault)
            try JSONEncoder().encode(config).write(to:bindingFile, options:.atomic)
            try files.removeItem(at:setupFlag)
        } catch { socialState = "setup_uncertain" }
    }
    func target() -> (list: EKCalendar, token: String)? {
        guard access() == "full" else { socialState = "needs_permission"; return nil }
        guard let bytes = try? Data(contentsOf:bindingFile),
              let config = try? JSONDecoder().decode(ListBinding.self, from:bytes),
              validID(config.token) else {
            if FileManager.default.fileExists(atPath:bindingDirectory.path) {
                if !socialState.hasPrefix("setup_") { socialState = "binding_unavailable" }
            } else if !FileManager.default.fileExists(atPath:setupFlag.path) {
                socialState = "setup_not_enabled"
            }
            return nil
        }
        createdList = config.created
        defaultUnchanged = defaultDigest() == config.previousDefaultDigest
        let matches = namedLists()
        guard matches.count == 1, let list = matches.first else {
            socialState = matches.isEmpty ? "missing_or_renamed" : "duplicate_name"; return nil
        }
        guard list.calendarIdentifier == config.listID, list.title == socialTitle, isICloud(list),
              list.source.sourceIdentifier == config.sourceID else { socialState = "binding_changed"; return nil }
        guard list.allowsContentModifications else { socialState = "read_only"; return nil }
        socialState = "bound"
        return (list,config.token)
    }
    func counters() -> (Int,Int,Int) {
        guard access() == "full" else { return (0,0,0) }
        let lists = store.calendars(for:.reminder)
        return (lists.count, lists.filter{$0.allowsContentModifications}.count, lists.filter(isICloud).count)
    }
    func showMenu() {
        let menu = NSMenu()
        let counts = counters()
        let state = access() == "full" ? "已授权 · 可访问 \(counts.0) 个清单，可写 \(counts.1) 个" :
                    (pending ? "请在系统弹窗中允许访问提醒事项" : "尚未获得提醒事项访问权限")
        let policy = target() == nil ? "「社交」清单未就绪" : "仅在「社交」清单创建或勾选本桥管理的提醒"
        for line in ["微信跟进桥 · 单次确认",state,summary,policy] {
            menu.addItem(withTitle:line,action:nil,keyEquivalent:"")
        }
        menu.addItem(.separator())
        if access() != "full" {
            let permission = menu.addItem(withTitle:"检查提醒事项授权…",action:#selector(requestAccess),keyEquivalent:"")
            permission.target = self
        }
        let check = menu.addItem(withTitle:"立即复核",action:#selector(report),keyEquivalent:"r")
        check.target = self
        menu.addItem(withTitle:"退出",action:#selector(NSApplication.terminate(_:)),keyEquivalent:"q")
        badge.menu = menu
    }
    func saveStatus(_ connected: Bool) {
        let counts = counters()
        let bound = target() != nil
        let state: [String:Any] = ["bridge_version":bridgeVersion, "authorization":access(),
            "accessible_lists":counts.0, "writable_lists":counts.1,"icloud_lists":counts.2,
            "connected":connected,"checked_at":ISO8601DateFormatter().string(from:Date()),
            "social_state":socialState, "social_bound":bound, "social_list_created":createdList,
            "default_unchanged":defaultUnchanged, "write_enabled":connected && bound]
        if let data = try? JSONSerialization.data(withJSONObject:state) {
            try? data.write(to:base.appendingPathComponent("status.json"),options:.atomic)
        }
    }

    func fresh(_ action: Action) -> Bool {
        let now = Int64(Date().timeIntervalSince1970 * 1000)
        return now < action.expires_ms && action.expires_ms <= now + 15000 &&
            (action.op == "complete" || action.expires_ms <= action.due_ms)
    }
    func readItem(_ id: String, action: Action) -> EKReminder? {
        guard let current = target(), current.token == action.binding,
              let item = store.calendarItem(withIdentifier:id) as? EKReminder,
              item.calendarItemIdentifier == id,
              item.calendar.calendarIdentifier == current.list.calendarIdentifier else { return nil }
        return item
    }
    // Each request has an exclusive reservation made before touching EventKit.
    // A second reservation on the original request prevents a second completion.
    func apply(_ action: Action, expectedBinding: String?) {
        guard validID(action.request_id), validID(action.delivery) else { return }
        func record(_ result: String) throws {
            let data = try JSONEncoder().encode(Receipt(delivery:action.delivery, result:result))
            try data.write(to:pendingReceipt, options:.atomic)
        }
        do {
            try record("unknown")
            try FileManager.default.createDirectory(at:attempts, withIntermediateDirectories:true)
            guard Darwin.mkdir(attempts.appendingPathComponent(action.request_id).path, 0o700) == 0 else { return }
            guard fresh(action) else { try record("expired"); return }
            store.reset()
            guard validID(action.origin_id), validID(action.binding), action.binding == expectedBinding,
                  let current = target(), current.token == action.binding,
                  action.due_ms > 0, action.due_ms < 253402214399000
            else { try record("failed"); return }
            let origin = attempts.appendingPathComponent(action.origin_id)
            let mapping = origin.appendingPathComponent("item.json")
            if action.op == "complete" {
                guard action.title.isEmpty, action.request_id != action.origin_id,
                      let bytes = try? Data(contentsOf:mapping),
                      let saved = try? JSONDecoder().decode(LocalItem.self, from:bytes),
                      saved.binding == action.binding, saved.dueMs == action.due_ms,
                      let item = readItem(saved.itemID, action:action),
                      !item.isCompleted, !item.hasRecurrenceRules, item.lastModifiedDate != nil,
                      try itemDigest(item) == saved.digest else { try record("failed"); return }
                guard fresh(action), access() == "full" else { try record("expired"); return }
                guard Darwin.mkdir(origin.appendingPathComponent("completion").path, 0o700) == 0
                else { return }
                item.isCompleted = true
                try store.save(item, commit:true)
                store.reset()
                guard let checked = readItem(saved.itemID, action:action), checked.isCompleted else { return }
                try record("completed")
                return
            }
            guard action.op == "create", action.request_id == action.origin_id,
                  !action.title.trimmingCharacters(in:.whitespacesAndNewlines).isEmpty,
                  action.title.count <= 200, action.title.rangeOfCharacter(from:.controlCharacters) == nil
            else { try record("failed"); return }
            let due = Date(timeIntervalSince1970:Double(action.due_ms)/1000)
            var calendar = Calendar(identifier:.gregorian)
            calendar.timeZone = .current
            let parts = calendar.dateComponents([.calendar,.timeZone,.year,.month,.day,.hour,.minute,.second], from:due)
            let item = EKReminder(eventStore:store)
            item.calendar = current.list
            item.title = action.title
            item.startDateComponents = parts
            item.dueDateComponents = parts
            item.addAlarm(EKAlarm(absoluteDate:due))
            guard fresh(action), access() == "full" else { try record("expired"); return }
            try store.save(item, commit:true)
            let itemID: String = item.calendarItemIdentifier
            store.reset()
            guard let saved = readItem(itemID, action:action), saved.title == action.title,
                  let date = saved.dueDateComponents?.date, !saved.isCompleted, !saved.hasRecurrenceRules,
                  calendar.isDate(date, equalTo:due, toGranularity:.minute),
                  let alarms = saved.alarms, alarms.count == 1,
                  timestamp(alarms[0].absoluteDate) == action.due_ms else { return }
            let reference = LocalItem(binding:action.binding, itemID:itemID, dueMs:action.due_ms,
                                      digest:try itemDigest(saved))
            try JSONEncoder().encode(reference).write(to:mapping, options:.atomic)
            try record("created")
        } catch {
            // A pre-existing reservation, crash or uncertain save stays unknown. Never call save again.
        }
    }

    @objc func report() {
        guard !checking else { return }
        timer?.invalidate()
        guard let s = settings else {
            summary = "缺少有效的私网配对配置"; saveStatus(false); showMenu(); return
        }
        checking = true
        prepareList()
        let counts = counters()
        let binding = target()?.token
        let headers = ["X-EventKit-Access: "+access(), "X-EventKit-Lists: "+String(counts.0),
                       "X-EventKit-Writable: "+String(counts.1), "X-EventKit-iCloud: "+String(counts.2),
                       "X-EventKit-Social: "+(binding ?? "none")]
        if !didReportSetup {
            saveStatus(false)
            didReportSetup = true
        }
        DispatchQueue.global(qos:.utility).async { [weak self] in
            let data = flushReceipt(s) ? exchange(s, path:"/v2/poll", headers:headers) : nil
            let result = data.flatMap { try? JSONDecoder().decode(Preview.self, from:$0) }
            DispatchQueue.main.async { [weak self] in
                guard let self = self else { return }
                self.checking = false
                var delay: TimeInterval = 15
                if let r = result, r.mode == "local_simulation" {
                    self.summary = r.ready ? "Ubuntu 在线 · 模拟到期待回复 \(r.reply) · 行动 \(r.task)" : "Ubuntu 已连接 · 暂停预览"
                    if let action = r.action { self.apply(action, expectedBinding:binding) }
                    self.saveStatus(true)
                    delay = binding == nil ? 15 : 0.1
                } else {
                    self.summary = "Ubuntu 未连接，请检查私网或回执"
                    self.saveStatus(false)
                }
                self.showMenu()
                self.timer = Timer.scheduledTimer(withTimeInterval:delay, repeats:false) { [weak self] _ in self?.report() }
            }
        }
    }
}
umask(0o077)
let application = NSApplication.shared
let bridge = Bridge()
application.delegate = bridge
application.setActivationPolicy(.accessory)
application.run()
