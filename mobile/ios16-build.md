# CCB Mobile：iOS 16 编译与真机验收

iPhone 是远程控制端，CCB、网关和各家 CLI 仍在主机运行。最低系统是
iOS 16.0；用新版 iOS SDK 编译不代表手机要升级到相同版本。

## 无签名检查

在 GitHub Actions 里手动运行 [CCB Mobile · iOS 16 compile check](../.github/workflows/ccb-ios16.yml)。
这个工作流需要先出现在默认分支上。它只读仓库，不需要签名密钥，不会发布。
它固定使用 [macos-26 镜像](https://github.com/actions/runner-images/blob/main/images/macos/macos-26-Readme.md#xcode)
中的 Xcode 26.3 和 Flutter 3.44.2，运行网关和平台回归测试，检查产物的
`MinimumOSVersion=16.0`、`iPhoneOS` 和 arm64。若镜像移除了指定 Xcode，
先复核工具链兼容性，再调整版本。

默认不上传产物。勾选 `upload_unsigned` 只保留三天的 `ccb-ios16-unsigned.app.zip`，
用于检查编译结果。**这不是可安装的 IPA**，也不等于真机验收通过。

本地可在安装了 Xcode 26.3、Flutter 3.44.2 和 CocoaPods 的 Mac 上复现。
让 Flutter 管理 SwiftPM 和旧插件的 CocoaPods 集成：

```bash
cd mobile/app
flutter pub get --enforce-lockfile
flutter analyze --no-pub --no-fatal-infos
flutter test --no-pub
flutter build ios --release --no-codesign --no-pub
```

## 签名导出 Ad Hoc IPA

1. 在 Mac 上打开 `ios/Runner.xcworkspace`，为 Runner 设置自己的 Apple 开发团队和唯一测试 Bundle ID。
   不覆盖现有安装；后续测试构建沿用同一个测试 Bundle ID，以便验证配对和升级。
   配置匹配的发布证书及包含目标设备的 [Ad Hoc 描述文件](https://developer.apple.com/help/account/provisioning-profiles/create-an-ad-hoc-provisioning-profile/)。
   只用免费 Personal Team 时，改用 Xcode 在自己的设备上短期测试，不走 Ad Hoc 分发。
2. 在 `mobile/app` 下运行 `flutter build ipa --release --export-method ad-hoc`。
   确认本次生成的文件在 `build/ios/ipa/` 下；只有 `.xcarchive` 不表示导出成功。
   若使用独立的受保护 macOS CI，临时导入签名材料，使用同一导出命令，完成后清理。
   不要把证书、密钥、描述文件或签名包提交到仓库或公开工作流。
3. 解包检查签名、最低版本和设备架构。将示例路径换成这一次导出的文件：

```bash
set -eu
ipa="build/ios/ipa/实际文件名.ipa"
out="$(mktemp -d)"
ditto -x -k "$ipa" "$out"
set -- "$out"/Payload/*.app
test "$#" -eq 1
app="$1"
test -f "$app/embedded.mobileprovision"
codesign --verify --deep --strict "$app"
test "$(/usr/libexec/PlistBuddy -c 'Print :MinimumOSVersion' "$app/Info.plist")" = 16.0
architectures=$(xcrun lipo "$app/Runner" -archs)
echo "Architectures: $architectures"
[[ " $architectures " == *" arm64 "* ]]
```

## iOS 16 真机必测

先用 Linux 或 WSL + tmux 的测试网关与一次性测试项目，不连接生产会话。原生 Windows/Herdr 的默认终端适配器不支持手机打开终端、读取历史或发消息，应单独验证宿主是否提供适配。

- 安装到已登记的手机，使用同版本网关和测试项目。从扫码、相册选码或手动输入完成配对；
  拒绝本地网络权限后应能在系统设置恢复并重试。关闭再打开 App，验证配对仍有效。
- 切换项目和 Agent，发送一条测试消息，确认送达一次；按权限测试终端显示与输入，
  以及无敏感内容的小文件上传、下载和打开。只读配对不能取得额外权限。
- 锁屏或切到其他 App 后再返回，检查能重新连上原会话、刷新内容且不重复发送。
  不把 Android 前台常驻服务、APK 更新或系统推送视为已在 iOS 上验证。
- 记录提交号、iOS 小版本、网关版本和失败步骤。不要记录配对码、访问令牌或完整会话内容。

参考：[Flutter iOS 打包](https://docs.flutter.dev/deployment/ios) ·
[Apple 工具链支持矩阵](https://developer.apple.com/xcode/system-requirements)。
