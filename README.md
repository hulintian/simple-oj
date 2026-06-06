# OJ Host Runner

一个用于在 host 机器上拉取代码、交叉编译、上传到远端板卡并运行测试的轻量工具。当前实现支持命令行运行、内置 Web 页面、日志查看，以及基于 `gdbserver` 的远程调试。

## 功能

- 从 Git 仓库克隆指定代码版本
- 在 host 端执行编译命令
- 通过 SSH/SCP 上传二进制和附加文件到远端机器
- 在远端机器运行程序并收集 stdout/stderr/退出码
- 支持测试输入、期望输出和退出码校验
- 支持 Web 页面触发运行和查看日志
- 支持 `gdbserver` 远程调试

## 环境要求

Host 机器需要：

```bash
sudo apt update
sudo apt install -y python3 git openssh-client
```

如果需要远程调试：

```bash
sudo apt install -y gdb-multiarch
```

远端板卡需要：

```bash
sudo apt install -y openssh-server
```

如果需要远程调试，板卡还需要：

```bash
sudo apt install -y gdbserver
```

编译工具需要按 `config.json` 里的 `build_cmd` 自行安装。例如示例配置使用了 `zig cc`，host 机器上必须能直接执行 `zig`。

## 快速开始

复制配置模板：

```bash
cp config.json.def config.json
```

编辑 `config.json`：

```json
{
  "repo": "https://gitcode.com/xxx/test.git",
  "commit": "main",
  "build_cmd": "zig cc -target aarch64-linux-musl main.c -o main",
  "binary": "main",
  "board": "rpi@10.0.0.22",
  "remote_dir": "/tmp/oj_run",
  "run_cmd": "./main",
  "timeout": 600
}
```

确认 host 可以免密 SSH 到板卡：

```bash
ssh rpi@10.0.0.22
```

运行一次任务：

```bash
python3 run_oj.py
```

## 配置说明

| 字段 | 说明 |
| --- | --- |
| `repo` | Git 仓库地址 |
| `commit` | 要 checkout 的分支、tag 或 commit，默认可用 `main` |
| `build_cmd` | 在 host 端源码目录里执行的编译命令 |
| `compile_timeout` | 编译超时时间，单位秒，默认 `60` |
| `binary` | 编译产物路径，相对于源码目录 |
| `board` | 远端板卡 SSH 地址，例如 `rpi@10.0.0.22` |
| `remote_dir` | 上传和运行程序的远端目录 |
| `run_cmd` | 在远端目录内执行的运行命令 |
| `timeout` | 单个测试运行超时时间，单位秒 |
| `logs_dir` | 日志目录，默认 `logs` |
| `upload_files` | 额外上传到板卡的文件或目录 |
| `testcases` | 测试用例列表 |
| `debug` | 远程调试配置 |

## 测试用例

可以在 `config.json` 中配置多个测试用例：

```json
{
  "testcases": [
    {
      "name": "sample",
      "input_file": "tests/input.txt",
      "expected_stdout_file": "tests/output.txt",
      "expected_exit_code": 0,
      "timeout": 5
    },
    {
      "name": "inline",
      "stdin": "hello\n",
      "expected_stdout": "hello from raspberry pi\n"
    }
  ]
}
```

支持的常用字段：

| 字段 | 说明 |
| --- | --- |
| `name` | 用例名称 |
| `stdin` | 直接写在配置里的标准输入 |
| `input_file` | 标准输入文件路径，相对于配置文件目录 |
| `expected_stdout` | 期望标准输出 |
| `expected_stdout_file` | 期望标准输出文件路径 |
| `expected_exit_code` | 期望退出码，默认 `0` |
| `timeout` | 当前用例超时时间 |
| `args` | 追加到 `run_cmd` 后面的命令行参数 |

## 多任务

可以通过 `tasks` 配置多个任务。任务会继承顶层配置，并覆盖同名字段：

```json
{
  "board": "rpi@10.0.0.22",
  "remote_dir": "/tmp/oj_run",
  "tasks": [
    {
      "name": "hello",
      "repo": "https://gitcode.com/xxx/hello.git",
      "commit": "main",
      "build_cmd": "zig cc -target aarch64-linux-musl main.c -o main",
      "binary": "main",
      "run_cmd": "./main"
    }
  ]
}
```

查看任务：

```bash
python3 run_oj.py --list
```

运行指定任务：

```bash
python3 run_oj.py --task hello
```

运行所有任务：

```bash
python3 run_oj.py --all
```

## Web 页面

启动 Web 服务：

```bash
python3 run_oj.py --web
```

默认监听 `0.0.0.0:8000`，同一网络里的其他机器可以访问：

```text
http://<host机器IP>:8000
```

指定端口：

```bash
python3 run_oj.py --web --port 8010
```

只允许本机访问：

```bash
python3 run_oj.py --web --host 127.0.0.1
```

## 远程调试

建议编译时加调试信息并关闭优化：

```json
{
  "build_cmd": "zig cc -g -O0 -target aarch64-linux-musl main.c -o main"
}
```

配置调试端口和 GDB：

```json
{
  "debug": {
    "gdbserver_port": 2345,
    "gdb": "gdb-multiarch"
  }
}
```

启动调试：

```bash
python3 run_oj.py --debug
```

工具会先编译和上传程序，然后通过 SSH 在板卡上启动：

```bash
gdbserver :2345 ./main
```

终端会打印一条本地 GDB 命令。另开一个终端执行它，例如：

```bash
gdb-multiarch /tmp/tmpxxxx/src/main -ex 'target remote 10.0.0.22:2345'
```

进入 GDB 后可以使用：

```gdb
break main
continue
next
print variable_name
```

停止调试时，在启动 `--debug` 的终端按 `Ctrl+C`。

## 日志

每次运行都会写入日志目录，默认是：

```text
logs/
```

日志目录里包含：

- clone、checkout、build、upload、run 等命令日志
- 每次测试的 stdout/stderr
- `summary.json`
- 失败时的 diff 文件

Web 页面会自动列出最近的运行记录。

## Host 端源码目录

每次运行时，host 端会使用 Python 临时目录克隆仓库：

```text
/tmp/tmpxxxx/src
```

任务结束后临时目录会自动删除。远端板卡只会保留上传到 `remote_dir` 的二进制、输入文件和额外上传文件。

## 部署为开机自启服务

建议部署到固定目录，例如：

```bash
sudo mkdir -p /opt/oj-hosts-test
sudo cp -r . /opt/oj-hosts-test/
```

创建 systemd 服务：

```bash
sudo nano /etc/systemd/system/oj-host.service
```

示例内容：

```ini
[Unit]
Description=OJ Host Web Runner
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=hlt
WorkingDirectory=/opt/oj-hosts-test
ExecStart=/usr/bin/python3 /opt/oj-hosts-test/run_oj.py --web --host 0.0.0.0 --port 8000 --config /opt/oj-hosts-test/config.json
Restart=always
RestartSec=3

[Install]
WantedBy=multi-user.target
```

把 `User=hlt` 改成实际运行服务的 Linux 用户。这个用户需要能读取项目目录、写入日志目录，并且能免密 SSH 到板卡。

启动并设置开机自启：

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now oj-host.service
```

查看状态：

```bash
systemctl status oj-host.service
```

查看实时日志：

```bash
journalctl -u oj-host.service -f
```

如果外部机器访问不了 Web 页面，检查防火墙：

```bash
sudo ufw allow 8000/tcp
```

## 常见问题

### 外部机器打不开 Web 页面

确认启动参数监听的是 `0.0.0.0`：

```bash
python3 run_oj.py --web --host 0.0.0.0
```

再检查防火墙、云服务器安全组、容器端口映射，以及访问地址是否使用了 host 机器的实际 IP。

### systemd 服务里 SSH 失败

systemd 使用的是 `oj-host.service` 里的 `User`。需要切换到这个用户确认 SSH 可以免密登录：

```bash
ssh rpi@10.0.0.22
```

### systemd 服务里找不到编译工具

systemd 环境变量较少。可以在 `build_cmd` 里使用绝对路径，或在服务文件里增加 `Environment=PATH=...`。

### 调试时断点不生效或看不到变量

确认编译命令包含 `-g -O0`，并且 GDB 打开的是 host 端本次编译出来的二进制。
