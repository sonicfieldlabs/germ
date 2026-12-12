import AppKit
import Darwin

final class AppDelegate: NSObject, NSApplicationDelegate {
    private var terminationSignalSources: [DispatchSourceSignal] = []

    func applicationDidFinishLaunching(_ notification: Notification) {
        installGracefulTerminationHandler(for: SIGTERM)
        installGracefulTerminationHandler(for: SIGINT)
        NSApp.setActivationPolicy(.regular)
        NSApp.activate(ignoringOtherApps: true)
    }

    private var checkingTermination = false

    func applicationShouldTerminate(_ sender: NSApplication) -> NSApplication.TerminateReply {
        guard !checkingTermination else { return .terminateLater }
        checkingTermination = true
        Task { @MainActor in
            let allowed = await DashboardProtection.canLeave()
            self.checkingTermination = false
            sender.reply(toApplicationShouldTerminate: allowed)
        }
        return .terminateLater
    }

    /// Route termination through AppKit so
    /// `willTerminateNotification` runs and the app can stop only the daemon
    /// process it owns before exiting.
    private func installGracefulTerminationHandler(for signalNumber: Int32) {
        Darwin.signal(signalNumber, SIG_IGN)
        let source = DispatchSource.makeSignalSource(signal: signalNumber, queue: .main)
        source.setEventHandler {
            NSApp.terminate(nil)
        }
        source.resume()
        terminationSignalSources.append(source)
    }
}
