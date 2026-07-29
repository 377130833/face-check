# 人脸验证测试系统

用于内网环境的 Flask/MySQL 人脸注册与登录测试项目。

登录流程：用户名和密码校验、画面质量筛选、静默活体检测、服务端随机动作挑战，以及人脸 1:1 比对。本项目适合内部测试和 PoC 验证；普通 RGB 摄像头无法可靠防御所有手机录像回放、虚拟摄像头和深度伪造攻击。

## 功能

- 自动创建本地 MySQL 数据库表和认证审计记录
- 五个姿态的人脸注册采集
- SFace 人脸特征提取与 1:1 向量比对
- 多帧静默活体检测和服务端随机动作验证
- 中文摄像头引导、画面质量提示与动作状态反馈

## 环境要求

- Windows 10/11 或 Linux
- 推荐 Python 3.10
- MySQL 8.0 或兼容版本
- 浏览器可识别的摄像头

## 启动方式

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
Copy-Item .env.example .env
python app.py
```

启动前请编辑 `.env`，填写本地 MySQL 连接信息。应用会自动创建配置中的数据库和表。启动后访问 `http://127.0.0.1:5000/register` 注册测试用户。

## 模型文件

项目在 `models/` 中包含运行所需 ONNX 模型：

- `detector_quantized.onnx`：YuNet 人脸检测模型
- `best_model_quantized.onnx`：静默活体检测模型
- `face_recognition_sface_2021dec.onnx`：SFace 人脸特征提取模型

## 安全说明

不要在非本地测试环境使用默认 `FLASK_SECRET_KEY`。人脸模板属于敏感个人信息，应限制数据库访问、加密备份、保留认证审计日志，并取得用户授权。

如果生产系统必须抵抗高质量手机录像回放，建议采用支持 RGB+NIR 近红外或深度摄像头的商业活体检测 SDK 和兼容硬件，而不是仅依赖普通 RGB 摄像头。
