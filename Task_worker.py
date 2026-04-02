import redis
import json
import time
import requests
import urllib.request
import urllib.parse
import base64
import io
import os
from PIL import Image
import websocket
import uuid

# === 配置 ===
REDIS_HOST = 'localhost'
REDIS_PORT = 6379
QUEUE_NAME = 'comfyui_tasks'  # Redis List 队列名
STATUS_PREFIX = 'task_status:' # Redis String/Hash 前缀
COMFYUI_SERVER = "127.0.0.1:8188"
OUTPUT_DIR = "./game_assets/"

r = redis.Redis(host=REDIS_HOST, port=REDIS_PORT, decode_responses=True)

# === 工具函数 ===
def upload_image_to_comfy(image_path):
    with open(image_path, "rb") as f:
        files = {"image": f}
        res = requests.post(f"http://{COMFYUI_SERVER}/upload/image", files=files)
        if res.status_code == 200:
            return res.json()["name"]
        else:
            raise Exception("上传参考图到 ComfyUI 失败！")

def get_image(filename, subfolder, folder_type):
    data = {"filename": filename, "subfolder": subfolder, "type": folder_type}
    url_values = urllib.parse.urlencode(data)
    req = urllib.request.Request(f"http://{COMFYUI_SERVER}/view?{url_values}")
    return urllib.request.urlopen(req).read()

def queue_prompt_ws(prompt_workflow, client_id):
    """向 ComfyUI 发送请求时，带上我们专属的 client_id"""
    p = {"prompt": prompt_workflow, "client_id": client_id}
    data = json.dumps(p).encode('utf-8')
    req = urllib.request.Request(f"http://{COMFYUI_SERVER}/prompt", data=data)
    response = urllib.request.urlopen(req)
    return json.loads(response.read())

def generate_yinlin_ws(user_prompt, pose_image_path):
    """
    V2.0 升级版：使用 WebSocket 取代暴力轮询
    """
    try:
        requests.get(f"http://{COMFYUI_SERVER}/system_stats", timeout=2)
    except:
        return None, "❌ 无法连接 ComfyUI，请检查后台。"

    if pose_image_path is None:
        return None, "⚠️ 请先上传参考图！"

    # 1. 生成一个本次会话的唯一标识符
    client_id = str(uuid.uuid4())
    print(f"\n🔌 [WebSocket] 准备建立连接, Client ID: {client_id}")

    # 2. 读取并修改 JSON 工作流
    with open("workflow_yinlin.json", "r", encoding="utf-8") as f:
        workflow = json.load(f)

    try:
        uploaded_pose_filename = upload_image_to_comfy(pose_image_path)
        
        base_prompt = "score_9, score_8, score_7, rating_safe, source_anime, masterpiece, best quality, very aesthetic, "
        workflow["20"]["inputs"]["string"] = base_prompt + user_prompt
        workflow["37"]["inputs"]["image"] = uploaded_pose_filename

        # 3. 🚀 建立 WebSocket 连接
        ws = websocket.WebSocket()
        ws.connect(f"ws://{COMFYUI_SERVER}/ws?clientId={client_id}")
        print("✅ [WebSocket] 连接已建立！")

        # 4. 发送任务到队列
        prompt_res = queue_prompt_ws(workflow, client_id)
        prompt_id = prompt_res['prompt_id']
        print(f"🚀 任务已提交, Prompt ID: {prompt_id}")

        # 5. 🎧 开启监听模式
        final_images = {}
        
        while True:
            out = ws.recv()
            if isinstance(out, str):
                message = json.loads(out)
                msg_type = message['type']
                
                if msg_type == 'progress':
                    continue
                
                elif msg_type == 'execution_success':
                    print("🎉 [WebSocket] 收到完成信号！")
                    if message['data']['prompt_id'] == prompt_id:
                        break
                        
                elif msg_type == 'executed':
                    if message['data']['prompt_id'] == prompt_id:
                        node_id = message['data']['node']
                        if 'images' in message['data']['output']:
                            final_images = message['data']['output']['images']
                            
        # 6. 关闭连接
        ws.close()
        print("🔌 [WebSocket] 连接已安全关闭。")

        # 7. 下载图片
        if not final_images:
            return None, "❌ 任务完成，但在输出中未找到图片。"
            
        image_info = final_images[0]
        img_bytes = get_image(image_info['filename'], image_info['subfolder'], image_info['type'])
        final_img = Image.open(io.BytesIO(img_bytes))
        
        return final_img, "🎉 生成成功！(由 WebSocket 驱动)"

    except Exception as e:
        import traceback
        traceback.print_exc()
        return None, f"❌ 运行报错: {str(e)}"

def process_task(task_id, prompt, image_path):
    """真正去调 ComfyUI 干活的逻辑"""
    print(f"[{task_id}] 👷 开始干活...")
    
    # 更新状态为 PROCESSING
    r.set(f"{STATUS_PREFIX}{task_id}", json.dumps({"status": "PROCESSING", "msg": "正在排队生成..."}))
    
    try:
        # 调用实际的生成逻辑
        final_img, msg = generate_yinlin_ws(prompt, image_path)
        
        if final_img is not None:
            result_path = f"{OUTPUT_DIR}{task_id}_result.png"
            final_img.save(result_path)
            
            # ✅ 更新状态为 DONE，并存入结果路径
            result_data = {
                "status": "DONE",
                "msg": msg,
                "result_path": result_path
            }
            r.set(f"{STATUS_PREFIX}{task_id}", json.dumps(result_data))
            # 设置结果 24 小时过期
            r.expire(f"{STATUS_PREFIX}{task_id}", 86400)
            
            print(f"[{task_id}] 🎉 任务完成！")
        else:
            # 生成失败
            r.set(f"{STATUS_PREFIX}{task_id}", json.dumps({"status": "ERROR", "msg": msg}))
            print(f"[{task_id}] ❌ 任务失败: {msg}")
        
    except Exception as e:
        print(f"[{task_id}] ❌ 任务失败: {e}")
        # ❌ 更新状态为 ERROR
        r.set(f"{STATUS_PREFIX}{task_id}", json.dumps({"status": "ERROR", "msg": str(e)}))

# === 主循环 (死循环监听队列) ===
if __name__ == "__main__":
    if not os.path.exists(OUTPUT_DIR):
        os.makedirs(OUTPUT_DIR)
        
    print("🚀 Worker 启动，正在监听 Redis 队列...")
    while True:
        # brpop 是阻塞读取。如果队列空了，脚本会在这里睡觉，不耗 CPU。
        # 只有队列里进了数据，它才会被唤醒（超时时间0表示无限等待）
        task = r.brpop(QUEUE_NAME, timeout=0) 
        
        if task:
            # task 是一个 tuple: (队列名, 取出的数据)
            task_data = json.loads(task[1])
            task_id = task_data['task_id']
            prompt = task_data['prompt']
            image_path = task_data['image_path']
            
            # 去干活！
            process_task(task_id, prompt, image_path)