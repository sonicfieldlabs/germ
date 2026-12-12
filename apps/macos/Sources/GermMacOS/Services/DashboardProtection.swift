import AppKit
import WebKit

/// All embedded windows share the managed service. Check each graph before
/// replacing one or stopping a service that another window may be using.
@MainActor
enum DashboardProtection {
    static let views = NSHashTable<WKWebView>.weakObjects()

    static func canLeave(_ target: WKWebView? = nil) async -> Bool {
        for view in views.allObjects where view.url != nil && (target == nil || view === target) {
            do {
                let allowed = try await view.evaluateJavaScript("window.germCanLeave?.() ?? true")
                if allowed as? Bool == false {
                    let alert = NSAlert()
                    alert.messageText = "A dashboard is busy or has unsaved audio"
                    alert.informativeText = "Finish the recording, generation or save and keep any unsaved audio before continuing."
                    alert.runModal()
                    return false
                }
            } catch {
                let alert = NSAlert()
                alert.messageText = "Could not check the dashboard"
                alert.informativeText = "Continuing could discard a recording or unsaved audio."
                alert.addButton(withTitle: "Cancel")
                alert.addButton(withTitle: "Continue")
                if alert.runModal() != .alertSecondButtonReturn { return false }
            }
        }
        return true
    }
}

/// AppKit can close a single SwiftUI window without terminating the app.
/// Keep SwiftUI's delegate for all other messages, including its close veto.
@MainActor
final class ProtectedDashboardView: WKWebView {
    private let closeGuard = WindowCloseGuard()

    override func viewDidMoveToWindow() {
        super.viewDidMoveToWindow()
        closeGuard.attach(to: self)
    }
}

@MainActor
private final class WindowCloseGuard: NSObject, NSWindowDelegate {
    private weak var original: NSWindowDelegate?
    private weak var view: WKWebView?
    private weak var guardedWindow: NSWindow?
    private var pending = false
    private var approved = false

    func attach(to view: WKWebView) {
        if guardedWindow?.delegate === self { guardedWindow?.delegate = original }
        self.view = view
        guardedWindow = view.window
        original = view.window?.delegate
        view.window?.delegate = self
    }

    func windowShouldClose(_ sender: NSWindow) -> Bool {
        if approved { return original?.windowShouldClose?(sender) ?? true }
        guard !pending, let view else { return false }
        pending = true
        Task { @MainActor in
            defer { pending = false }
            guard await DashboardProtection.canLeave(view), sender === guardedWindow else { return }
            approved = true
            sender.performClose(nil)
            approved = false
        }
        return false
    }

    override func responds(to selector: Selector!) -> Bool {
        super.responds(to: selector) || original?.responds(to: selector) == true
    }

    override func forwardingTarget(for selector: Selector!) -> Any? {
        original?.responds(to: selector) == true ? original : super.forwardingTarget(for: selector)
    }
}
