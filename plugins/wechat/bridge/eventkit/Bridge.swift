import AppKit
import Darwin
import EventKit
import Foundation

let base = FileManager.default.homeDirectoryForCurrentUser
    .appendingPathComponent("Library/Application Support/WeChatReminderBridge")
let bridgeVersion = "0.2.0"
let pendingReceipt = base.appendingPathComponent("pending-receipt.json")
let attempts = base.appendingPathComponent("attempts")
struct Settings: Decodable { let endpoint: String; let token: String; let anchor: Data }
struct Action: Decodable {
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
          ["created","failed","expired","unknown"].contains(r.result),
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
    func target() -> EKCalendar? {
        guard access() == "full", let list = store.defaultCalendarForNewReminders(),
              list.allowsContentModifications else { return nil }
        return list
    }
    func counters() -> (Int,Int,Int) {
        guard access() == "full" else { return (0,0,0) }
        let lists = store.calendars(for:.reminder)
        return (lists.count, lists.filter{$0.allowsContentModifications}.count, lists.filter{
            $0.source.sourceType == .calDAV && $0.source.title.localizedCaseInsensitiveContains("iCloud")
        }.count)
    }
    func showMenu() {
        let menu = NSMenu()
        let counts = counters()
        let state = access() == "full" ? "已授权 · 可访问 \(counts.0) 个清单，可写 \(counts.1) 个" :
                    (pending ? "请在系统弹窗中允许访问提醒事项" : "尚未获得提醒事项访问权限")
        let policy = target() == nil ? "默认清单不可写" : "只在默认清单创建逐条确认的提醒"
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
        let state: [String:Any] = ["bridge_version":bridgeVersion, "authorization":access(),
            "accessible_lists":counts.0, "writable_lists":counts.1,"icloud_lists":counts.2,
            "connected":connected,"checked_at":ISO8601DateFormatter().string(from:Date()),
            "write_enabled":connected && target() != nil]
        if let data = try? JSONSerialization.data(withJSONObject:state) {
            try? data.write(to:base.appendingPathComponent("status.json"),options:.atomic)
        }
    }

    func fresh(_ action: Action) -> Bool {
        let now = Int64(Date().timeIntervalSince1970 * 1000)
        return now < action.expires_ms && action.expires_ms <= now + 15000 && action.expires_ms <= action.due_ms
    }
    // Reserve once before touching EventKit. Persist no reminder text or Apple identifiers.
    func apply(_ action: Action, expectedCalendar: String?) {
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
            guard let list = target(), list.calendarIdentifier == expectedCalendar,
                  !action.title.trimmingCharacters(in:.whitespacesAndNewlines).isEmpty,
                  action.title.count <= 200, action.title.rangeOfCharacter(from:.controlCharacters) == nil
            else { try record("failed"); return }
            let due = Date(timeIntervalSince1970:Double(action.due_ms)/1000)
            var calendar = Calendar(identifier:.gregorian)
            calendar.timeZone = .current
            let parts = calendar.dateComponents([.calendar,.timeZone,.year,.month,.day,.hour,.minute,.second], from:due)
            let item = EKReminder(eventStore:store)
            item.calendar = list
            item.title = action.title
            item.startDateComponents = parts
            item.dueDateComponents = parts
            item.addAlarm(EKAlarm(absoluteDate:due))
            guard fresh(action), access() == "full" else { try record("expired"); return }
            try store.save(item, commit:true)
            guard let saved = store.calendarItem(withIdentifier:item.calendarItemIdentifier) as? EKReminder,
                  saved.calendar.calendarIdentifier == list.calendarIdentifier, saved.title == action.title,
                  let date = saved.dueDateComponents?.date,
                  calendar.isDate(date, equalTo:due, toGranularity:.minute), saved.hasAlarms else { return }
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
        let counts = counters()
        let calendarID = target()?.calendarIdentifier
        let headers = ["X-EventKit-Access: "+access(), "X-EventKit-Lists: "+String(counts.0),
                       "X-EventKit-Writable: "+String(counts.1), "X-EventKit-iCloud: "+String(counts.2),
                       "X-EventKit-Default: "+(calendarID == nil ? "0" : "1")]
        DispatchQueue.global(qos:.utility).async { [weak self] in
            let data = flushReceipt(s) ? exchange(s, path:"/v2/poll", headers:headers) : nil
            let result = data.flatMap { try? JSONDecoder().decode(Preview.self, from:$0) }
            DispatchQueue.main.async { [weak self] in
                guard let self = self else { return }
                self.checking = false
                var delay: TimeInterval = 15
                if let r = result, r.mode == "local_simulation" {
                    self.summary = r.ready ? "Ubuntu 在线 · 模拟到期待回复 \(r.reply) · 行动 \(r.task)" : "Ubuntu 已连接 · 暂停预览"
                    if let action = r.action { self.apply(action, expectedCalendar:calendarID) }
                    self.saveStatus(true)
                    delay = calendarID == nil ? 60 : 0.1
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
