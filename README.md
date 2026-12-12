# xr-onerobot-lerobot

H1 示教机上的示教网页。在已经装好的官方环境里单独运行，调用 `~/h1_env.sh` 里的 LeRobot 和 H1 适配器。不引用其他工程的代码。

浏览器里可以看头部、左、右三路画面和关节角度。可以只遥操，也可以按设定时长录一段。录制和遥操不会同时进行。点「开始录制」时会按官方 `lerobot-record` 的方式自动进入遥操：给主臂发握手 `20`，整机跟着主臂动，同时把这一段写入数据集。

## 环境

在示教机上使用。需要：

- `~/h1_env.sh`（ROS 2、LeRobot、`onero_h1` 适配器）
- `/etc/zenoh/ros.env`（相机话题走 Zenoh；没有这个文件时画面是空的）
- 桌面启动还需要 Firefox 和 `gnome-terminal`

默认相机话题：

| 画面 | 话题 |
| --- | --- |
| 头部 | `/head/camera/rgb` |
| 左 | `/left/camera/rgb` |
| 右 | `/right/camera/rgb` |

话题不同时，启动前设置：

```bash
export XR_CAMERA_TOPICS='head=/head/camera/rgb,left=/left/camera/rgb,right=/right/camera/rgb'
```

关节显示读取：

- 示教臂：`/left/joint_states`、`/right/joint_states`
- 整机：`/left_joint_states`、`/right_joint_states`

## 桌面启动

把本仓库放在示教机的 `~/xr-onerobot-lerobot`。把 `示教.desktop` 复制到桌面后双击。

双击会打开一个终端，先加载 `~/h1_env.sh` 和 `/etc/zenoh/ros.env`，再启动页面，并打开浏览器 `http://127.0.0.1:8765`。日志显示在这个终端里。关闭窗口或按 Ctrl+C 会停止页面。

页面已经在跑时，再双击只会打开浏览器，并在新终端里跟随已有日志，不会再启动第二个进程。

首次把图标放到桌面后，如果系统提示不可信，选择允许启动：

```bash
cp ~/xr-onerobot-lerobot/示教.desktop ~/Desktop/示教.desktop
chmod +x ~/xr-onerobot-lerobot/start-page.sh ~/Desktop/示教.desktop
gio set ~/Desktop/示教.desktop metadata::trusted true
```

## 命令行启动

```bash
source ~/h1_env.sh
set -a
source /etc/zenoh/ros.env
set +a
cd ~/xr-onerobot-lerobot
python app.py
```

默认监听 `0.0.0.0:8765`。示教机自己打开 `http://127.0.0.1:8765`，同一局域网的电脑打开 `http://<示教机IP>:8765`。

```bash
python app.py --host 0.0.0.0 --port 8765
```

只执行 `source ~/h1_env.sh` 而不加载 Zenoh 时，页面能开，三路画面是空的。双击启动已经包含这一步。

## 页面

- **进入遥操**：主臂带动整机，不写数据集。再点一次退出。
- **开始录制**：先填时长（默认 300 秒）、任务描述、数据集 ID 和帧率。开始后这四项不能改。到时自动保存，并语音说「录制时间到，正在保存」。
- **结束并保存**：提前结束这一段并写入。保存要几秒。保存过程中不要关闭页面，也不要中断这个进程，否则这一段会丢。录完后示教臂会保持重力补偿不卸力，下一段直接进入遥操姿态，不再掉臂。
- **释放示教臂**：空闲且示教臂处于保活状态时可用。收工下电前用手扶住示教臂后再点击释放。
- **头部调整**：单独向 `/head/joint_states/update` 发送角度指令，支持抬头/低头（`±5°`）、左转/右转（`±5°`）和回正 `0°`。
- **已录数据**：在画面右侧列出数据集，支持同步**回放**三路 MP4 视频和**删除**。正在录制时不能删，执行遥操或录制时不能打开回放。

数据集 ID 默认是 `xrrobot/fold`。实际 ID 会在这个名字后面加时间戳，回放和训练用保存后显示的那一个。数据写到 `HF_LEROBOT_HOME`，官方环境默认是 `~/lerobot_datasets`。每次只录一段，不上传到 Hub。

预览是推流，有新的完整画面就更新，不完整的图会丢掉，上一张好画面留在屏幕上。数据集帧率用页面上的数值，默认 30。

同一时间只能遥操或录制。开始后机械臂会移动，先确认周围没有人或物体挡着。

## 文件

| 文件 | 作用 |
| --- | --- |
| `app.py` | 网页服务 |
| `session.py` | 遥操和录制，走官方 LeRobot 接口 |
| `cameras.py` | 单独订阅相机和关节，不连接机械臂 |
| `head_control.py` | 单独订阅和发布头部角度话题 |
| `dataset_store.py` | 列出和删除已录数据 |
| `static/index.html` | 页面 |
| `start-page.sh` | 桌面双击时运行的脚本 |
| `示教.desktop` | 桌面图标 |
| `test_session.py` | 不连接硬件的检查 |

本地检查：

```bash
python3 -m unittest test_session.py
```

## 发布 Release

仓库配置了 GitHub Actions（[release.yml](.github/workflows/release.yml)）：通过测试后会自动打包 `.tar.gz`、`.zip` 和 `SHA256SUMS.txt` 并发布 GitHub Release。

```bash
git tag -a v0.1.0 -m "Release v0.1.0"
git push origin v0.1.0
```

也可以在 GitHub 仓库的 **Actions -> Release -> Run workflow** 手动输入 `v*` 标签触发发布。
