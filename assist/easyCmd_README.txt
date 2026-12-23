easyCmd — zsh 实时历史命令菜单

安装 / 复制到其他电脑
安装脚本使用 Bash 和 Linux 基础工具。easyCmd 运行只需 zsh，Oh My Zsh 可选。
Ubuntu/Debian 上会检测并自动安装缺少的依赖。依赖齐全时无需 sudo；
需要安装系统软件时，apt 需要联网，普通用户可能需要输入 sudo 密码。
其他系统请先用自己的包管理器安装缺少的工具。Python 和 Node.js 仅供开发测试使用。

方法一：下载后本地安装（已有 zsh 时可离线）
1. 下载仓库后进入 assist 目录，或把 easyCmd.zsh、load_easyCmd.zsh、
   install_easyCmd.sh 放在同一目录。
2. 在该目录运行：
   bash install_easyCmd.sh
   也可双击 install_easyCmd.sh 并选择“运行”或“在终端运行”。
   缺少 zsh 时会尝试用 apt 补齐。在终端运行时，安装完成后会进入一个配置好的 zsh。
   只安装可加 --no-shell。

方法二：终端一键在线安装（无需手动下载仓库）
需要网络。将下面一整行复制到目标电脑的终端执行，SSH 会话也可以：

   bash -c 'set -e; packages=(); command -v zsh >/dev/null || packages+=(zsh); command -v curl >/dev/null || packages+=(curl ca-certificates); if (( ${#packages[@]} )); then command -v apt-get >/dev/null || { echo "请先安装 zsh 和 curl"; exit 1; }; apt=(apt-get); if (( EUID != 0 )); then command -v sudo >/dev/null || { echo "请让管理员安装缺少的依赖"; exit 1; }; apt=(sudo -- apt-get); fi; "${apt[@]}" update; "${apt[@]}" install -y "${packages[@]}"; fi; dir=$(mktemp -d); trap '\''rm -rf -- "$dir"'\'' EXIT; base=https://raw.githubusercontent.com/lim2001/tools/main/assist; for file in install_easyCmd.sh easyCmd.zsh load_easyCmd.zsh; do curl -fsSL --connect-timeout 10 --max-time 60 "$base/$file" -o "$dir/$file"; done; bash "$dir/install_easyCmd.sh" --no-shell'

命令先检查 zsh 和 curl，按需用 apt 补齐。然后从 GitHub 的 main 分支下载三个必要文件，
下载完成后安装并清理临时文件。

安装器将文件放到 ~/.local/share/easyCmd，并在需要修改时备份
${ZDOTDIR:-$HOME}/.zshrc。重复安装可更新版本，加载配置只保留一份。
新开的 zsh 会自动启用。当前窗口已经是 zsh 时可立即加载：
   source "$HOME/.local/share/easyCmd/load_easyCmd.zsh"
如果当前窗口用的是 Bash，可运行 zsh 进入配置好的 shell。

使用
输入时匹配历史；匹配结果统一按最后一次使用的先后排列，最近使用的在前。
前缀、子串、模糊匹配不再区分排序优先级；长短命令平权，没有长度扣分。
重复命令仅保留最近的一条；再次执行后移到前面。
默认保留最近 10000 条原始历史的搜索范围，筛选去重后作为候选。
历史缓存在后台整理，提示符先就绪；首次下拉候选会稍后准备好。
后续刷新期间继续使用已有候选，后台结果不会替换你已选中的项目。
逐字搜索使用按顺序消费字符的匹配方式，避免重复字符造成通配符回溯卡顿。
菜单绘制只计算命中位置；紧凑模糊匹配预算不限制连续子串结果或历史搜索范围。
内部键表切换不再让 vi-mode 每个按键重算提示符，真实 vi 模式切换保持原有刷新。
空输入按 ↑/↓ 或首次按 → 显示最近历史，并灰字预览第一条。
输入时列表默认没有选中项。第一次按 ↓ 选择第一条，真实输入和光标保留，候选以灰字预览。
Tab/→ 确认候选；主动选择后 Enter 执行候选，否则执行真实输入。
列表从 0 编号。Alt+0 到 Alt+9 直接执行当前可见列表从 0 数起的对应行。滚动后 Alt+0 仍执行第一条可见命令。
鼠标单击填入但不执行，列表保留供再次选择；回车执行，或双击同一项直接执行。
双击默认间隔 400 毫秒，需在同一位置附近；编辑、切换条目或收起菜单会取消连续点击。
Ctrl-G 收起菜单。
初始 10 行，第 11 条扩展至最多 20 行，此后滚动；小终端按可用高度显示。
PageUp/PageDown 调取原生历史；Esc 保持原生 vi 行为。
已有输入且未选择菜单时，Tab/→ 保持用户原有的补全行为。

复制与粘贴（Terminator）
可选区域鼠标插件：将 easyCmd_terminator.py 复制到 ~/.config/terminator/plugins/，
在 Terminator 的“首选项 → 插件”启用 EasyCmdMouseRegion，重新启动 Terminator。
需 easyCmd v32 或更新版本；适用于本机 Linux 上的 Terminator GTK3/VTE。
启用后，仅候选列表区域内的普通左键点击交给 easyCmd；列表外可正常拖选，
右键菜单、中键粘贴、滚轮和带修饰键的点击始终保留终端原生行为。
列表文字本身可用 Shift+拖选复制。鼠标移动不向 zsh 发送事件。
插件验证当前前台进程和实际显示行；缩放后旧区域失效，菜单重新绘制后恢复。
菜单数据仅暂存在用户私有的 XDG_RUNTIME_DIR/easycmd-mouse-v1，收起或执行后删除。
新窗口/分屏自动发现；远程 SSH、tmux 等不透传本机桥接，沿用原来的鼠标模式。
未安装此插件或使用其他终端时，下拉列表仍使用整窗鼠标协议：
用 Shift+右键 打开菜单、Shift+拖选 选择文字，或先 Ctrl-G 收起列表。
终端默认复制/粘贴为 Ctrl+Shift+C / Ctrl+Shift+V，实际以终端快捷键设置为准。
若把复制改为 Ctrl+C，保留 Terminator 的 Smart copy：有选区时复制，无选区时中断。
把粘贴改为 Ctrl+V 会占用 Shell 的原样输入键和 Vim 的块选择键；这是终端层的设置。

配置（在 .zshrc 的 easyCmd 加载块之前设置）
EASYCMD_MAX_HIST=10000
EASYCMD_MAX_SHOW=20
EASYCMD_DOUBLE_CLICK_MS=400  # 双击间隔毫秒数；0 禁用双击执行
EASYCMD_COLOR_TEXT=fg=default  # 菜单正文色；可设为固定色，避免继承其他插件的颜色
EASYCMD_COLOR_HOVER=bg=23,fg=255
EASYCMD_COLOR_PREVIEW=fg=8
黑底终端低亮度配色示例（正文和匹配字在选择前后保持相同颜色）：
EASYCMD_COLOR_TEXT=fg=246
EASYCMD_COLOR_MATCH=fg=#5f9f5f
EASYCMD_COLOR_HOVER=bg=235,fg=246
EASYCMD_COLOR_HOVER_MATCH=fg=#5f9f5f
诊断命令：easyCmd-diag

当前运行环境是 zsh，不能直接 source 到 Bash。
从旧名称升级时，安装器替换常见旧加载行；当前窗口加载新版会清理旧钩子。
旧 HIST_FUZZY_* 配置会在升级时迁移到 EASYCMD_*；新配置请使用 EASYCMD_*。

兼容性：支持新版 Oh My Zsh vi-mode 的重绘回调与旧版语法高亮并用。
自动修复旧高亮包装器造成的回调循环，并向 vi-mode 传递真实编辑模式，保留可视选择的光标恢复行为。
