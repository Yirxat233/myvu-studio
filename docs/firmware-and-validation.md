# 固件材料与实机验收

## 1. 从固件中读出第一张图

早期实验选用 Flyme XR `1.0.11.53` 参考镜像。工具先校验镜像大小、SHA-256 和构建标记，再读取关机字标的 4 位索引图及调色板。原图为 144 × 36，每字节存两个像素。能正确还原字标，就有了一个可以目视检查的基准。[参考镜像的固定版本](https://github.com/BimaPDev/SmartGlasses/blob/01a374068fba8730b4b497a82bacfda730412428/Reverse/firmware/firmware_1.0.11.53.zip)

| 从参考固件提取的原图 | 自制测试像素 |
| --- | --- |
| ![绿色 MYVU 字标的八倍放大图](images/wordmark-reference.png) | ![离线替换后生成的网格与交叉线测试图](images/wordmark-test.png) |

**复现实验。** 将上述 ZIP 中的 `platform_tester.bin` 放到本地工作目录。在仓库根目录执行以下命令。预期镜像大小为 7,042,632 字节，SHA-256 为 `1bde4643cfc0d25dcf6b738adecdf941995332c55e19ff038600a5a5f9abfd61`。

```powershell
$reference = Read-Host "输入 platform_tester.bin 的完整路径"
Get-FileHash -Algorithm SHA256 -LiteralPath $reference
py -3.10 firmware_lab\bitmap_lab.py $reference --out output\wordmark-read
```

打开 `output/wordmark-read/original-8x.png` 核对字标后，可另外生成一份带自制像素的离线分析副本。输出目录使用新名称，便于保留两次实验结果。

```powershell
py -3.10 firmware_lab\bitmap_lab.py $reference --out output\wordmark-compare --verified-reference-wordmark MYVU
```

其中 `.analysis.bin` 仅供离线比较。眼镜上的像素投屏依赖兼容 FWC_STREAM6 / MVB1 的显示接收端。11 月 22 日的会话记录了原包信息、两次 OTA 尝试和重启后的投屏表现。原始安装包及独立刷写日志尚未找回。[FWC_STREAM6 部署记录](fwc-stream6-deployment-record.md)

## 2. 一张桌面画面如何到达镜片

1. Studio 从桌面、窗口或浏览器共享取得图像，按选定预设缩放、二值化，得到 640 × 480 单色像素。每行 80 字节，一张图共 38,400 字节。
2. 电脑与上一幅图比较。小范围变化以 16 行为单位打包，相邻变化区域可以合并。整帧携带 24 字节 MVB1 头，共 38,424 字节；单个 16 行区域含头共 1,304 字节。MVB1 记录序号、目标区域和像素校验值。
3. 当前工作台通过 BLE 发送像素。设备上兼容的接收端解释 MVB1 并更新显示。RFCOMM 可同时连接，供原生提词等功能使用。
4. 浏览器右侧预览由电脑端生成。检验眼镜实际收到的内容时，需要再向设备请求一张截图，然后对照文字、方向和像素。[电脑端 MVB1 实现](../m5/web/mvb1.py)

## 3. 真机验收顺序

先按 [Windows 部署说明](../README.md#在-windows-上运行) 配好工作台。在模拟模式跑通测试卡后，连接实机，按下表逐项检查。

| 检查 | 做法 | 观察结果 |
| --- | --- | --- |
| 连接 | 确认 Windows 蓝牙已打开，扫描自己的设备，再使用它的地址连接 | 顶部显示实机已连接。选择双通道时，可在界面核对 RFCOMM 是否已建立。 |
| 方向 | 用画板写一行大字，旁边画一条斜线，然后请求真机截屏 | 截图中的文字可正向阅读，斜线和椭圆的位置与画布一致。 |
| 更新 | 改动画面中一个小区域，等发送完成再截屏 | 新图案出现在目标区域。设备回传会占用传输时间，不能用截图下载耗时推算显示延迟。 |
| 文稿 | 导入示例 Word，先核对预览正文，再送入提词器并翻页 | 镜片能显示选中的新文字。扫描图或只有图片的文稿需要先提取可编辑文字。 |

本次实机一组回传在纵向第 64 至 415 行核对七个矩形标记，共 4,480 个亮像素，校验区域内像素差异为零。下面保留这次设备回传的正向 PNG。[查看原始尺寸回传图](images/lens-pattern.png)

## 常见现象

| 现象 | 排查方式 |
| --- | --- |
| 模拟正常，实机只更新原生通知 | 用测试卡和真机截图核实像素路径，同时确认设备固件是否具备 MVB1 接收能力。 |
| 能用 BLE，双通道连接失败 | 确认使用 64 位 CPython 3.10 和项目虚拟环境，检查 Windows 配对状态及 `winsdk` 是否已安装。可先用 `--mode ble` 核实像素投屏。 |
| 后台抓桌面一直是黑的 | 在用户桌面的终端启动 Studio，或用 Edge / Chrome 选择「浏览器共享屏幕 / 窗口」，在浏览器弹窗中选定要共享的画面。 |
| 等几秒后镜片变黑 | 检查「空闲自动黑屏」时间。发送新的图案或改变桌面内容，应能唤醒画面。 |
| 固件单元测试出现跳过 | 常规像素测试使用内置样本。涉及参考固件的三个测试需要把已核验的 `.53` 镜像放在 `output/research/firmware/reference-1.0.11.53-platform_tester.bin` 后重新运行。 |
