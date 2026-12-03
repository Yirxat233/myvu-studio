# MYVU Studio

在 Windows 上把桌面、手写画板或 Word 文稿送到魅族 MYVU 眼镜。Studio 在本机运行，浏览器提供控制界面，眼镜通过蓝牙接收画面。没有眼镜时，可以用模拟器体验投屏、导入文稿和翻页。

## 眼镜投屏实拍

[![21 秒实拍：镜头从 MYVU 眼镜移向电脑屏幕，透过镜片可见绿色投影](docs/media/myvu-lens-preview.webp)](docs/media/myvu-lens-demo.mp4)

视频先拍到电脑和眼镜，再透过镜片拍下网页和画板的投影。[下载带原声的完整视频（1080p MP4，21 秒）](docs/media/myvu-lens-demo.mp4?raw=1)

## 工作台界面

![MYVU Studio 实时投屏页，模拟器正在显示内置测试卡](docs/images/studio-stream.png)

*工作台实截。这里选择内置测试卡，右侧显示电脑端预览。下方的「眼镜实际收到的画面」来自设备回传。*

## 从固件到部署

| 阶段 | 操作 | 成功标志 |
| --- | --- | --- |
| 1 · 固件资源验证 | 在已知版本的参考镜像中提取 144 × 36 的 MYVU 字标，检查调色板和像素顺序 | 能从镜像独立还原原图，并对照自制测试图 |
| 2 · 确认眼镜端能力 | 真机像素投屏需要兼容 FWC_STREAM6 / MVB1 的显示接收端。电脑发送 640 × 480 单色图，可整帧刷新，也可仅更新变化区域 | 发出带有方向标记的图案后，能从眼镜取回相同图案 |
| 3 · 部署 Windows 工作台 | 克隆本仓库及蓝牙客户端子模块，安装 Python 依赖，先启动模拟器 | 浏览器可打开工作台并用内置测试卡投屏 |
| 4 · 连接与验收 | 在 Windows 启用蓝牙，使用自己的眼镜地址连接，先发测试卡，再切换到桌面、画板或文稿 | 在「设备」中导出眼镜截图，核对文字方向和图案位置 |

2026 年 11 月 22 日的 DSH 会话保留了 FWC_STREAM6 的构建输出、两次 OTA 尝试和重启后的现场反馈。12 月又用眼镜回传截图验证了画板和像素刷新。原始安装包及独立刷写日志尚未找回。持有原厂固件的设备可先运行模拟器，实机像素投屏需确认接收端兼容性。[FWC_STREAM6 部署时间线与原包校验值](docs/fwc-stream6-deployment-record.md) · [固件材料与实机验收](docs/firmware-and-validation.md)

## 在 Windows 上运行

准备 Windows 电脑、Git 和带 Tk 的 64 位 CPython 3.10。在 PowerShell 中执行以下命令。私有仓库需要使用有访问权限的 GitHub 账号克隆。

```powershell
git clone --recurse-submodules https://github.com/Yirxat233/myvu-studio.git
cd myvu-studio
py -3.10 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe m5\web\server.py --mode sim
```

打开 [本机工作台](http://127.0.0.1:8099/)。在「实时投屏 → 画面来源」选「内置局部刷新测试卡」，再点「开始投屏」。如果第一次克隆时漏了子模块，在仓库根目录运行 `git submodule update --init --recursive`。

**切换到真机。** 在 Windows 蓝牙设置中配对自己的眼镜。可在 Studio 的「设备 → 扫描附近眼镜」查看名称及地址。按 Ctrl+C 停止刚才的模拟服务，然后在同一目录启动双通道模式。

```powershell
$glasses = Read-Host "输入自己的眼镜蓝牙地址"
.\.venv\Scripts\python.exe m5\web\server.py --mode rfcomm --address $glasses
```

回到工作台，查看顶部连接状态。投屏画面优先走 BLE，双通道连接成功后还可使用 RFCOMM 原生提词。只使用 BLE 时，把启动参数改为 `--mode ble`。默认地址为本机回环地址，服务端口为 8099。若端口已占用，可指定 `--port 8100` 并打开对应端口。

## 常用操作

| 功能 | 在工作台怎么用 |
| --- | --- |
| 桌面或窗口投屏 | 在「实时投屏」选择主屏幕、指定窗口或浏览器共享。浏览器会让你选择共享内容。画面上有小范围变化时，Studio 尽量只发变化区域。 |
| 同步画板 | 在「画板」启用「绘制时同步到镜片」。连续书写时，上一笔发送期间的新变化会合并成下一次更新。 |
| 导入文稿 | 在「文件上传」拖入 Word（.doc / .docx）、OpenDocument（.odt）、TXT 或 Markdown，单文件上限 10 MB。核对提取的正文，点「用提词器打开」，再发送或翻页。文件在浏览器本地读取。 |
| 镜片截图 | 在「设备」请求真机截屏，等待传输完成。导出保存在仓库的 `build/out/glass-exports/` 目录。 |

![在文件上传页导入 Word 示例文稿后显示的可编辑正文](docs/images/studio-documents.png)

## 眼镜实际收到的画面

| 画板回传 | 刷新与方向校验 |
| --- | --- |
| ![眼镜回传的矩形、椭圆、斜线和 DRAW TEST 文字](docs/images/lens-drawing.png) | ![从同一副眼镜回传的分布在上下两侧的白色定位标记](docs/images/lens-pattern.png) |
| 文字朝向和线条形状可直接核对。 | 在校验区域内，4,480 个亮像素与发送稿逐像素吻合。 |

## 延迟实测

同一副眼镜、同一张 38,424 字节的整帧，每种链路连续发送 5 次，取中位数。下表记录电脑端发送调用耗时。镜片实际显现的端到端延迟尚未计时。

| 测试条件 | 发送中位数 |
| --- | ---: |
| 调整前，实际走 BLE | 141 ms |
| 同一帧通过 RFCOMM | 395 ms |
| 双通道已连接，画面走 BLE | 121 ms |

在约 1,200 字的中文示例稿上，复用排版后，后续翻页的排版时间从约 94 ms 降至 4 ms。浏览器画板测试中，按下后 49 ms 发出了首个请求，最终画布与最后一次请求中的图像一致。这两项测量分别反映本地排版和浏览器发起请求的时间。

## 代码与验证

- `m5/web/` 包含工作台、图像转换、MVB1 编解码、蓝牙调度与浏览器前端。
- `runtime/proj/` 包含连接适配、设备截图解码等工具。蓝牙客户端固定在上游 v0.3 对应提交。[Meizu-Myvu-Client](https://github.com/Panny777/Meizu-Myvu-Client/tree/2a7b4ba975b409cab2acc3d8eba4f1af8e981d79)
- `firmware_lab/` 包含可独立运行的固件资源实验和测试。旧版 Word 读取组件的许可声明位于 [第三方声明](m5/web/static/vendor/word97-NOTICES.txt)。

在仓库根目录运行离线测试。Studio 测试会启动临时端口上的模拟服务。

```powershell
.\.venv\Scripts\python.exe m5\web\test_studio.py
.\.venv\Scripts\python.exe -m unittest firmware_lab.test_bitmap_lab -v
```
