// 画程序坞图标：icon.swift <输出的 1024 PNG>
import Cocoa
let n: CGFloat = 1024
let rep = NSBitmapImageRep(bitmapDataPlanes: nil, pixelsWide: 1024, pixelsHigh: 1024, bitsPerSample: 8, samplesPerPixel: 4,
                           hasAlpha: true, isPlanar: false, colorSpaceName: .deviceRGB, bytesPerRow: 0, bitsPerPixel: 0)!
NSGraphicsContext.current = NSGraphicsContext(bitmapImageRep: rep)
let r = NSRect(x: 100, y: 100, width: n - 200, height: n - 200)
NSColor(srgbRed: 29/255, green: 78/255, blue: 216/255, alpha: 1).setFill()
NSBezierPath(roundedRect: r, xRadius: 186, yRadius: 186).fill()
let s = NSAttributedString(string: "me", attributes: [.font: NSFont.systemFont(ofSize: 420, weight: .heavy),
                                                      .foregroundColor: NSColor.white, .kern: -18])
let z = s.size()
s.draw(at: NSPoint(x: (n - z.width) / 2 - 6, y: (n - z.height) / 2 + 24))
try! rep.representation(using: .png, properties: [:])!.write(to: URL(fileURLWithPath: CommandLine.arguments[1]))
