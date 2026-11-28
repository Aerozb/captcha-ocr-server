# OCR 运行、部署与排障

维护入口见 [AGENTS.md](../AGENTS.md)。命令从项目目录执行。

## 安装与管理

Windows 10/11 下双击 `OCR服务管理.bat`，依次执行 `[1] 一键安装或更新`、`[6] 部署自检`、`[2] 后台启动`。已有调度器管理本服务时不要重复安装；独立自启入口为 `[7] 安装开机自启`。

```powershell
powershell -ExecutionPolicy Bypass -File scripts\安装依赖.ps1
powershell -ExecutionPolicy Bypass -File scripts\部署自检.ps1
powershell -ExecutionPolicy Bypass -File scripts\启动服务-后台.ps1
```

支持 Python 3.10–3.12；`rapidocr-onnxruntime` 1.4.x 不支持 Python 3.13。共享解析器优先项目 `.venv`，再找兼容系统解释器。缺少兼容版本时安装脚本下载带固定 SHA-256 校验的 Python 3.12.10，以当前用户安装；缓存位于系统临时目录的 `captcha-ocr-server-python`。移动或换机后重新执行安装，重建无效环境，并重新生成当前机器的自启路径。

菜单按子脚本退出码显示结果。后台服务由 `Win32_Process.Create` 启动独立隐藏进程，`cmd.exe` 重定向输出；菜单调用不要接 `| Out-Host`，否则继承的管道可能阻止菜单返回。前台调试会打开独立窗口，但仍以健康响应判断就绪。

## 更新与健康验证

启动器健康快路径不会重启旧代码，更新后要明确执行：

```powershell
powershell -ExecutionPolicy Bypass -File scripts\停止服务.ps1
powershell -ExecutionPolicy Bypass -File scripts\启动服务-后台.ps1
Invoke-RestMethod http://127.0.0.1:17898/
```

核对 `logs/startup-history.log` 中的 `using python:` 和进程命令行，确认解释器、项目路径及当前机器。停止脚本仅处理本项目服务；venv stub 启动基础解释器形成两个父子进程属正常。

## 自启与机器隔离

独立计划任务 `ExmailCaptchaOcrServer` 有登录、开机延迟 30 秒、每 10 分钟自愈三个触发器。动作通过 `conhost.exe --headless` 启动 PowerShell。启动器幂等，健康时直接返回且不刷历史日志。

本地盘使用 S4U；映射网络盘由安装器改用 Interactive，必须有交互登录后才可访问映射路径。不能从另一机器的任务注册成功推断本机已部署，也不能假设改为 UNC 就能在该任务账户下访问共享目录。先核验真实机器身份、路径和任务登录类型。

安装或启动改动的验收应在允许中断服务时进行：停止本项目服务，手动触发任务，检查 `LastTaskResult`、监听 PID、解释器和 HTTP 健康。验证自愈时停止后等触发器恢复；不要只看到返回码 0 就判定成功。已有其他调度器管理本服务时更新其绑定，不重复注册项目任务。

共享目录中的 `logs/` 可能混有不同机器的记录，先按解释器路径、进程与任务来源区分，不能只按时间排序。

## 日志保留规则

当前实现中，健康快路径不写 `startup-history.log`；历史超过 2000 行时保留后半段。不是按 512 KB 轮转。

`ocr-server-*.log` 仅在以下条件全部成立时按七天保留期删除：不是本次启动文件、未被进程占用、文件名时间可解析，且文件名时间与 `LastWriteTime` 中较新的一个也已过期。被锁定或无法解析的文件保留。不要退回只看文件名或修改时间的规则。

## 时钟跳变与服务消失

遇到开机时间异常、NTP 校正跳变或日志乱序时，先检查系统时间同步状态。

```powershell
Get-Date
Get-Service w32time
w32tm /query /status
powercfg /a
```

结合事件查看器中的 Time-Service 35/52、任务计划 Operational、Kernel-Power 和应用错误记录核对启动、校时和退出顺序。判断 RTC 电池问题还需核对重启前后固件/系统时钟及硬件情况；没有错误日志并不能证明一定被待机回收。不要自动修改校时服务、最大纠偏范围或硬件设置。

服务本身没有空闲退出逻辑；进程消失时同时排查崩溃、任务/用户结束、系统电源与安全软件。周期自愈提供恢复机会，但不替代故障定位。
