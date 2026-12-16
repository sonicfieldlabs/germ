import AppKit
import LocalAuthentication
import Security

// Private stdin only. This helper is launched directly by the owner on macOS.
let op = CommandLine.arguments.last!
let query: [String:Any] = [
    kSecClass as String: kSecClassGenericPassword,
    kSecAttrService as String: "org.sonicfield.germ.external",
    kSecAttrAccount as String: "elevenlabs"
]
func checked(_ result: OSStatus) {
    if result != errSecSuccess { exit(1) }
}
switch op {
case "set":
    let key = FileHandle.standardInput.readDataToEndOfFile()
    guard !key.isEmpty else { exit(1) }
    let values = [kSecValueData as String:key]
    let status = SecItemUpdate(query as CFDictionary, values as CFDictionary)
    if status == errSecItemNotFound {
        checked(SecItemAdd(query.merging(values){_,v in v} as CFDictionary,nil))
    } else { checked(status) }
case "remove":
    let status = SecItemDelete(query as CFDictionary)
    if status != errSecItemNotFound { checked(status) }
case "get","status":
    var lookup = query
    lookup[kSecReturnData as String] = op == "get"
    if op == "status" { let context = LAContext(); context.interactionNotAllowed = true; lookup[kSecUseAuthenticationContext as String] = context }
    var item: CFTypeRef?
    checked(SecItemCopyMatching(lookup as CFDictionary,&item))
    if op == "get", let data = item as? Data { FileHandle.standardOutput.write(data) }
case "review":
    let display = String(decoding: FileHandle.standardInput.readDataToEndOfFile(),as:UTF8.self)
    let ctx = LAContext()
    guard ctx.canEvaluatePolicy(.deviceOwnerAuthenticationWithBiometrics,error:nil) else { exit(1) }
    let app = NSApplication.shared
    app.setActivationPolicy(.accessory)
    app.activate(ignoringOtherApps:true)
    let alert = NSAlert()
    alert.messageText = "Send this prompt to ElevenLabs once?"
    alert.informativeText = "This may charge your account even after cancellation or a timeout. Review the entire payload and confirm you have permission under the applicable plan and input terms."
    let scroll = NSScrollView(frame:NSRect(x:0,y:0,width:510,height:290))
    scroll.hasVerticalScroller = true
    let text = NSTextView(frame:scroll.bounds)
    text.isEditable = false
    text.isVerticallyResizable = true
    text.string = display
    scroll.documentView = text
    alert.accessoryView = scroll
    alert.addButton(withTitle:"Cancel")
    alert.addButton(withTitle:"Approve once")
    guard alert.runModal() == .alertSecondButtonReturn else { exit(1) }
    ctx.evaluatePolicy(.deviceOwnerAuthenticationWithBiometrics,localizedReason:"Approve one paid ElevenLabs request in GERM") { ok,_ in exit(ok ? 0 : 1) }
    RunLoop.main.run()
    exit(1)
default: exit(1)
}
