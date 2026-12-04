# WorkBuddy Local Console

Windows 本地 WorkBuddy 网关控制台与账号调度工具。使用 Python 标准库，无需额外 Python 依赖；聊天转发由单独安装的第三方网关提供。

## 功能

- 一键后台启动网关、账号调度器和网页控制台。
- 国内 / 国际账号登录入口、重复账号检查和凭据有效期诊断。
- 按积分包到期顺序统一调度账号，限制同时启用的账号数量。
- 本地聊天、额度展示、服务启停、脱敏日志查看。
- 国际奖励明细只读核对；不会自动发起国际活跃对话或宣称奖励必定到账。

## 安装与启动

1. 安装 Python 3.10 或以上版本，将 `python.exe` 和 `pythonw.exe` 所在目录加入 PATH。
2. 从 [CangShui/workbuddy-gateway Releases](https://github.com/CangShui/workbuddy-gateway/releases) 单独下载 Windows 网关，将其放到本目录并命名为 `workbuddy-gateway.exe`。本项目历史适配基于 v1.13.7；其他版本的参数、接口与授权行为需另行验证。仓库不分发该二进制。
3. 在本目录执行以下命令生成本地 API 密钥（保存在被 Git 忽略的 `apikey.txt`）：

   ```powershell
   python -c "import secrets,pathlib; p=pathlib.Path('apikey.txt'); p.open('x',encoding='utf-8').write('sk-wb-'+secrets.token_hex(24))"
   ```

4. 国内账号运行 `login-cn.bat`；国际账号运行 `login-intl.bat`，在电脑浏览器完成授权。
5. 双击 `start-all.vbs`，然后访问 [本地控制台](http://127.0.0.1:8318)。关闭网页不停止后台；使用网页“停止全部”或 `stop-all.vbs` 退出。

网关地址为 `http://127.0.0.1:8317/v1`。客户端 API Key 使用本机 `apikey.txt` 第一行。新账号先进入 `pool/`，由调度器移动到 `auths/`；默认只启用一个账号。

系统计划任务是可选项，执行 `register-income-task.ps1` 后会定期运行现有国内活动任务及国际只读奖励查询。安装前请先阅读脚本与[使用说明](使用说明.md)。

## 验证

```powershell
python -m unittest -q test_dashboard.py test_reliability.py test_international.py test_rewards.py test_services.py test_auth_health.py
node test_chat_ui.cjs
```

测试使用临时目录、模拟凭据及本地 HTTP 服务；Windows 原生进程测试只控制自己创建的测试进程。Node.js 仅用于页面测试，日常运行不依赖 Node.js。

## 本地数据与边界

账号凭据、API 密钥、日志、运行状态、缓存、研究副本与备份不提交。请勿通过 Issue 或截图公开令牌；即使私有仓库也不应保存登录凭据。

本项目包含调用第三方服务的个人本地工具，上游接口、权益和活动规则可能变化；请仅管理自己有权使用的账号。令牌授权失效后需要本人重新登录，自动续期无法恢复服务端已经撤销的授权。

## 来源

网关依赖与站点协议参考 [CangShui/workbuddy-gateway](https://github.com/CangShui/workbuddy-gateway)。积分解析和国际站兼容研究参考 [changexbc/workbuddy-switch](https://github.com/changexbc/workbuddy-switch)、[Zhengyuuuui/workbuddy2api](https://github.com/Zhengyuuuui/workbuddy2api) 等，具体固定版本与观察记录见[GitHub 国际站调研](GitHub国际站调研.md)和[国际站奖励核查](国际站奖励核查.md)。第三方项目及其文档的权利归各自作者所有。

本仓库用于保存和维护本地项目；尚未为项目整体指定开源许可证。
