# 云托管 / 任意容器平台通用镜像：全项目只用 Python 标准库，不需要装依赖
FROM python:3.11-slim

WORKDIR /app
COPY . .

# 平台注入自己的端口时以平台为准；这里默认 80，与云托管的「服务端口」保持一致
ENV PORT=80 \
    HOST=0.0.0.0 \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

EXPOSE 80

# 首次启动会用仓库内的离线清单 + 核录表自动建库（不联网），随后监听 0.0.0.0:80
CMD ["python", "app.py"]
