; 藕粉视频流水线 —— 安装包定义
; 编译：ISCC.exe install.iss    产物：dist\藕粉视频流水线_安装包_<版本>.exe
;
; 两个必须这么写的地方，改之前先看理由：
;
; 1) PrivilegesRequired=lowest + 装到 {localappdata}\Programs
;    软件要在 exe 同级的 data\、素材库\、ai库\ 里写东西。装到
;    C:\Program Files 普通用户没写权限，建库就会失败，表现是"打开就白屏"。
;    装用户目录虽然不好找，但整套流程不需要管理员，也不会触发 UAC。
;
; 2) 不带 PrivilegesRequiredOverridesAllowed
;    留了它，用户就能选"给所有用户安装"，又回到 Program Files 的坑里。

#define AppName "藕粉视频流水线"
; 版本号唯一来源是 version.py。build_exe.py 会带着 /DAppVer=x.y.z 来编译，
; 这里的默认值只是「手动双击 ISCC 也能编译」的兜底 —— 两边对不上时以传参为准。
#ifndef AppVer
  #define AppVer "1.0.0"
#endif
#define AppExe "藕粉视频流水线.exe"
#define SrcDir "dist\藕粉视频流水线"

[Setup]
AppId={{8F3A5C21-7B4D-4E9A-9C6F-2D1B8E4A7F30}
AppName={#AppName}
AppVersion={#AppVer}
AppVerName={#AppName} {#AppVer}
AppPublisher=春泥家藕粉
AppComments=本地素材与配音流水线
DefaultDirName={localappdata}\Programs\{#AppName}
DefaultGroupName={#AppName}
DisableProgramGroupPage=yes
PrivilegesRequired=lowest
; 必须关掉：Inno 默认会沿用注册表里上一次的安装目录，实测在这台机器上
; 直接跳到了 D:\Chen\Install（用户放各种软件的总目录），完全不可预测。
; 交付给别人更不能赌这个 —— 对方上次装过别的版本就会落到奇怪的地方。
UsePreviousAppDir=no
OutputDir=dist
OutputBaseFilename=藕粉视频流水线_安装包_{#AppVer}
SetupIconFile=assets\app.ico
UninstallDisplayIcon={app}\{#AppExe}
UninstallDisplayName={#AppName}
Compression=lzma2/max
SolidCompression=yes
WizardStyle=modern
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
AllowNoIcons=yes
ShowLanguageDialog=no
CloseApplications=yes
RestartApplications=no
MinVersion=10.0

[Languages]
Name: "cn"; MessagesFile: "tools\inno\ChineseSimplified.isl"

[Tasks]
Name: "desktopicon"; Description: "创建桌面快捷方式"; GroupDescription: "附加任务："

[Dirs]
Name: "{app}\data\uploads"
Name: "{app}\data\audio"
Name: "{app}\logs"
Name: "{app}\素材库"
Name: "{app}\ai库"
Name: "{app}\工程"

[Files]
Source: "{#SrcDir}\*"; DestDir: "{app}"; Excludes: "config\app.json"; \
    Flags: ignoreversion recursesubdirs createallsubdirs
; 用户在设置页改过端口和 Key，卸载时别删，重装要「继承」。
; 这里必须是 onlyifdoesntexist，不能写 ignoreversion —— 后者是无条件覆盖，
; 表现就是重装一次端口、配音、工作流 ID 全被重置成打包那台机器的值。
Source: "{#SrcDir}\config\app.json"; DestDir: "{app}\config"; \
    Flags: onlyifdoesntexist uninsneveruninstall

[Icons]
Name: "{group}\{#AppName}"; Filename: "{app}\{#AppExe}"
; 网页版：走 bat，双击后用系统默认浏览器打开，不弹桌面窗口
Name: "{group}\{#AppName}（网页版）"; Filename: "{app}\网页版.bat"; \
    WorkingDir: "{app}"; IconFilename: "{app}\{#AppExe}"
Name: "{group}\停止服务（网页版用）"; Filename: "{app}\停止服务.bat"; \
    WorkingDir: "{app}"; IconFilename: "{app}\{#AppExe}"
Name: "{group}\首次使用说明"; Filename: "{app}\首次使用.txt"
Name: "{group}\卸载 {#AppName}"; Filename: "{uninstallexe}"
Name: "{autodesktop}\{#AppName}"; Filename: "{app}\{#AppExe}"; Tasks: desktopicon

[Run]
Filename: "{app}\{#AppExe}"; Description: "立即启动 {#AppName}"; \
    Flags: nowait postinstall skipifsilent

[UninstallDelete]
; 只清日志。素材、工程、ai库都是用户的，卸载不碰
Type: filesandordirs; Name: "{app}\logs"
