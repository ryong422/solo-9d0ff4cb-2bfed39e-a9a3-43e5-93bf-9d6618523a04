FROM python:3.12-slim

WORKDIR /app

COPY app/requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -r /app/requirements.txt

COPY app/ /app/
COPY tests/ /app/tests/

EXPOSE 8080
# 启动时幂等建表 / 物化视图并播种演示订单，失败则不启动容器
CMD ["python", "main.py"]
