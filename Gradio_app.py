import gradio as gr
import redis
import json
import uuid
import time
import os
import shutil
import hashlib

r = redis.Redis(host='localhost', port=6379, decode_responses=True)
QUEUE_NAME = 'comfyui_tasks'
STATUS_PREFIX = 'task_status:'
USER_PREFIX = 'user:'
USER_TASKS_PREFIX = 'user_tasks:'
USER_TASKSEQ_PREFIX = 'user_task_seq:'
USER_TASK_MAP_PREFIX = 'user_task_map:'

def hash_password(password):
    return hashlib.sha256(password.encode()).hexdigest()

def register_user(username, password):
    if r.exists(f"{USER_PREFIX}{username}"):
        return "用户名已存在"
    r.hset(f"{USER_PREFIX}{username}", "password", hash_password(password))
    return "注册成功"

def login_user(username, password):
    stored_hash = r.hget(f"{USER_PREFIX}{username}", "password")
    if stored_hash and stored_hash == hash_password(password):
        return True, username
    return False, "用户名或密码错误"

def add_task_to_user(username, task_id):
    # 生成用户自增任务ID+时间戳，便于前端展示
    seq = r.incr(f"{USER_TASKSEQ_PREFIX}{username}")
    display_id = f"{seq}-{int(time.time())}"
    r.hset(f"{USER_TASK_MAP_PREFIX}{username}", display_id, task_id)

    score = time.time()
    r.zadd(f"{USER_TASKS_PREFIX}{username}", {display_id: score})
    return display_id

def get_user_tasks(username):
    key = f"{USER_TASKS_PREFIX}{username}"
    try:
        return r.zrevrange(key, 0, -1)
    except redis.ResponseError:
        # 迁移旧的 set 数据到 zset
        tasks = r.smembers(key)
        r.delete(key)
        score = time.time()
        for task in tasks:
            r.zadd(key, {task: score})
        return r.zrevrange(key, 0, -1)

def submit_task(prompt, image, username):
    """用户点击生成按钮：只负责把任务丢进 Redis"""
    if image is None: return "请上传图片", None, ""
    if not username: return "请先登录", None, ""
    
    # 1. 生成唯一任务 ID
    task_id = str(uuid.uuid4())[:8] # 取前8位即可
    
    # 保存上传的图片到本地
    upload_dir = "./uploads/"
    if not os.path.exists(upload_dir):
        os.makedirs(upload_dir)
    image_path = f"{upload_dir}{task_id}_pose.png"
    shutil.copy(image, image_path)
    
    # 2. 组装任务数据
    task_data = {
        "task_id": task_id,
        "prompt": prompt,
        "image_path": image_path,
        "username": username
    }
    
    # 3. 写入初始状态 (PENDING)
    r.set(f"{STATUS_PREFIX}{task_id}", json.dumps({"status": "PENDING", "msg": "任务已提交，等待处理..."}))
    
    # 4. 把任务推入 Redis List (lpush 从左边进，worker 从右边 brpop 出)
    r.lpush(QUEUE_NAME, json.dumps(task_data))
    
    # 5. 绑定任务到用户（返回前端展示ID）
    display_id = add_task_to_user(username, task_id)
    
    return f"任务已提交！您的单号是: {display_id}", None, display_id

def check_status(task_id):
    """轮询按钮：去 Redis 查状态"""
    if not task_id: return "请输入任务单号", None
    
    status_json = r.get(f"{STATUS_PREFIX}{task_id}")
    if not status_json:
        return "❌ 找不到该任务，可能已过期或 ID 错误", None
        
    data = json.loads(status_json)
    status = data['status']
    msg = data['msg']
    
    if status == "DONE":
        result_path = data.get('result_path')
        if result_path and os.path.exists(result_path):
            return f"✅ {msg}", result_path
        else:
            return "✅ 生成成功，但图片未找到", "./placeholder.png"
    elif status == "ERROR":
        return f"❌ {msg}", "./placeholder.png"
    else:
        # PENDING 或 PROCESSING
        return f"⏳ {msg} (可以随时刷新页面，凭单号回来查询)", "./placeholder.png"

def get_user_task_statuses(username):
    tasks = get_user_tasks(username)
    statuses = []
    valid_tasks = []

    task_map = r.hgetall(f"{USER_TASK_MAP_PREFIX}{username}") or {}

    for display_id in tasks:
        task_id = task_map.get(display_id, display_id)
        status_json = r.get(f"{STATUS_PREFIX}{task_id}")
        if not status_json:
            continue
        data = json.loads(status_json)
        # 忽略失败/报错任务，不出现在列表中
        if data['status'] in ['ERROR', 'FAILED']:
            continue
        statuses.append(f"任务 {display_id}: {data['status']} - {data['msg']}")
        valid_tasks.append(display_id)

    status_text = "\n".join(statuses) if statuses else "暂无任务"
    return status_text, gr.update(choices=valid_tasks, value="")

def check_user_task_status(username, task_id):
    if not username:
        return "请先登录", "./placeholder.png"
    if not task_id:
        return "请选择任务", "./placeholder.png"
    
    # 检查任务是否属于用户
    user_tasks = get_user_tasks(username)
    if task_id not in user_tasks:
        return "该任务不属于您，或任务ID错误", None

    # 通过 display_id 解析真实 task_id
    task_map = r.hgetall(f"{USER_TASK_MAP_PREFIX}{username}") or {}
    internal_task_id = task_map.get(task_id, task_id)

    # 查询状态
    status_json = r.get(f"{STATUS_PREFIX}{internal_task_id}")
    if not status_json:
        return "❌ 找不到该任务，可能已过期", None
        
    data = json.loads(status_json)
    status = data['status']
    msg = data['msg']
    
    if status == "DONE":
        result_path = data.get('result_path')
        if result_path and os.path.exists(result_path):
            return f"✅ {msg}", result_path
        else:
            return "✅ 生成成功，但图片未找到", "./placeholder.png"
    elif status == "ERROR":
        return f"❌ {msg}", "./placeholder.png"
    else:
        return f"⏳ {msg}", "./placeholder.png"

# === 前端界面 ===
with gr.Blocks(theme=gr.themes.Soft()) as app:
    current_user = gr.State("")
    
    gr.Markdown("# 🏭 企业级异步 AI 资产管线 (Redis 版)")
    
    with gr.Tabs():
        with gr.TabItem("登录/注册"):
            with gr.Row():
                with gr.Column():
                    gr.Markdown("### 注册")
                    reg_username = gr.Textbox(label="用户名")
                    reg_password = gr.Textbox(label="密码", type="password")
                    reg_btn = gr.Button("注册")
                    reg_out = gr.Textbox(label="注册结果")
                    
                with gr.Column():
                    gr.Markdown("### 登录")
                    login_username = gr.Textbox(label="用户名")
                    login_password = gr.Textbox(label="密码", type="password")
                    login_btn = gr.Button("登录")
                    login_out = gr.Textbox(label="登录结果")
        
        with gr.TabItem("提交任务"):
            with gr.Row():
                with gr.Column():
                    prompt_input = gr.Textbox(label="Prompt")
                    img_input = gr.Image(label="参考图", type="filepath")
                    submit_btn = gr.Button("🚀 提交任务", variant="primary")
                    
                with gr.Column():
                    task_id_box = gr.Textbox(label="任务单号")
                    status_out = gr.Textbox(label="系统状态")
                    result_img = gr.Image(label="生成结果")
        
        with gr.TabItem("我的任务"):
            task_status_display = gr.Textbox(label="任务状态", lines=10)
            refresh_btn = gr.Button("刷新任务状态")
            
            gr.Markdown("### 查询特定任务")
            task_dropdown = gr.Dropdown(label="选择任务查询", choices=[], value="")
            query_status = gr.Textbox(label="查询结果")
            query_result_img = gr.Image(label="查询结果图片")
    
    # 注册事件
    reg_btn.click(fn=register_user, inputs=[reg_username, reg_password], outputs=[reg_out])
    
    # 登录事件
    def login_and_set_user(username, password):
        success, msg = login_user(username, password)
        if success:
            return msg, username
        return msg, ""
    
    login_btn.click(fn=login_and_set_user, inputs=[login_username, login_password], outputs=[login_out, current_user])
    
    # 提交任务事件
    submit_btn.click(fn=submit_task, inputs=[prompt_input, img_input, current_user], outputs=[status_out, result_img, task_id_box])
    
    # 刷新任务状态
    refresh_btn.click(fn=get_user_task_statuses, inputs=[current_user], outputs=[task_status_display, task_dropdown])
    
    # 查询任务
    task_dropdown.change(fn=check_user_task_status, inputs=[current_user, task_dropdown], outputs=[query_status, query_result_img])

if __name__ == "__main__":
    app.launch()