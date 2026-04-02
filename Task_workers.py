import redis
import json
import time
import requests
import urllib.request
import io
import os
import argparse
from PIL import Image

# === Redis 配置 (必须是中心化的，所有 Worker 连同一个 Redis) ===
REDIS_HOST = 'localhost' # 如果 Worker 也在本地，填 localhost。如果 Worker 部署在云端，这里要填你本地 Redis 的公网 IP 或用内网穿透。
REDIS_PORT = 6379
QUEUE_NAME = 'comfyui_tasks'
STATUS_PREFIX = 'task_status:'
OUTPUT_DIR = "./game_assets/"

r = redis.Redis(host=REDIS_HOST, port=REDIS_PORT, decode_responses=True)

class ComfyWorker:
    def __init__(self, worker_id, comfy_url):
        self.worker_id = worker_id
        self.comfy_url = comfy_url # 例如: "127.0.0.1:8188" 或 "u12345.seetacloud.com:8443"

    def _build_url(self, path):
        base_url = self.comfy_url.rstrip('/')
        if not base_url.startswith('http://') and not base_url.startswith('https://'):
            base_url = 'http://' + base_url
        return f"{base_url}/{path.lstrip('/')}"

    def upload_image(self, image_path):
        with open(image_path, "rb") as f:
            files = {"image": f}
            url = self._build_url('/upload/image')
            res = requests.post(url, files=files)
            if res.status_code == 200:
                return res.json()["name"]
            raise Exception(f"上传失败, 状态码: {res.status_code}")

    def queue_prompt(self, workflow):
        # 本地 workflow_yinlin.json 是节点直接对象，需要包一层 prompt
        # 云端 workflow_yinlin2.json 已经是 {"prompt": {...}}，直接发即可
        if 'prompt' in workflow:
            payload = workflow
        else:
            payload = {'prompt': workflow}

        data = json.dumps(payload).encode('utf-8')
        url = self._build_url('/prompt')
        headers = {
            'Content-Type': 'application/json',
            'User-Agent': 'ComfyUI-Worker/1.0'
        }
        print(f"DEBUG queue_prompt payload keys: {list(payload.keys())}, endpoint={url}")
        req = urllib.request.Request(url, data=data, headers=headers, method='POST')
        response = urllib.request.urlopen(req)
        return json.loads(response.read())

    def get_history(self, prompt_id):
        url = self._build_url(f'/history/{prompt_id}')
        req = urllib.request.Request(url)
        response = urllib.request.urlopen(req)
        return json.loads(response.read())

    def fetch_image(self, filename, subfolder, folder_type):
        data = {"filename": filename, "subfolder": subfolder, "type": folder_type}
        url_values = urllib.parse.urlencode(data)
        url = self._build_url(f'/view?{url_values}')
        req = urllib.request.Request(url)
        return urllib.request.urlopen(req).read()

    def process_task(self, task_id, prompt, image_path):
        print(f"[{self.worker_id}] 👷 抢到任务 [{task_id}]，分配至节点 [{self.comfy_url}]...")
        r.set(f"{STATUS_PREFIX}{task_id}", json.dumps({"status": "PROCESSING", "msg": f"由 {self.worker_id} 节点生成中..."}))
        
        try:
            # 1. 检查节点存活
            stats_url = self._build_url('/system_stats')
            requests.get(stats_url, timeout=5)

            # 2. 判断是本地还是云端，选择对应的工作流
            is_local = 'localhost' in self.comfy_url or '127.0.0.1' in self.comfy_url
            
            if is_local:
                # 本地工作流：使用 workflow_yinlin.json
                workflow_file = "workflow_yinlin.json"
                prompt_node = "20"
                image_node = "37"
                base_prompt = "score_9, score_8, score_7, masterpiece, best quality, "
                is_text_field = "string"  # 本地节点20使用 "string" 字段
            else:
                # 云端工作流：使用 workflow_yinlin2.json
                workflow_file = "workflow_yinlin2.json"
                prompt_node = "3"
                image_node = "17"
                base_prompt = "masterpiece,best quality,amazing quality,very aesthetic,absurdres,newest,scenery, 1girl, yinlinx, echoset1 outfit, purple eyes,long hair, ponytail,  red hair, circle facial mark, hairband, upper body, floating hair, colorful theme, evil smile, closed mouth, relaxed eyes, hand up, japanese lantern, portrait, dynamic pose,  magical atmosphere, swirling energy, light waves, sparkling particles,paper lantern,mountain, dynamic lighting, ambient light,"  # 云端直接使用用户输入的prompt
                is_text_field = "text"   # 云端节点3使用 "text" 字段
            
            # 3. 读取工作流并上传参考图
            with open(workflow_file, "r", encoding="utf-8") as f:
                workflow = json.load(f)
            uploaded_filename = self.upload_image(image_path)
            
            # 4. 设置对应节点的参数
            if is_local:
                # 本地工作流直接使用节点
                workflow[prompt_node]["inputs"][is_text_field] = base_prompt + prompt
                workflow[image_node]["inputs"]["image"] = uploaded_filename
            else:
                # 云端工作流需要通过 "prompt" 键访问
                workflow["prompt"][prompt_node]["inputs"][is_text_field] = base_prompt + prompt
                workflow["prompt"][image_node]["inputs"]["image"] = uploaded_filename

            # 5. 提交任务
            print(f"[{self.worker_id}] 📤 发送workflow到 {self.comfy_url}/prompt")
            try:
                prompt_res = self.queue_prompt(workflow)
                prompt_id = prompt_res['prompt_id']
                print(f"[{self.worker_id}] ✅ 任务提交成功，prompt_id: {prompt_id}")
            except Exception as e:
                print(f"[{self.worker_id}] ❌ queue_prompt失败: {e}")
                raise

            # 6. 轮询结果 (云端 WebSocket 不稳，稳妥起见用轮询，或者你自己在外面包一层 WS)
            while True:
                history = self.get_history(prompt_id)
                if prompt_id in history:
                    break
                time.sleep(2)
            
            # 7. 下载并保存
            outputs = history[prompt_id]['outputs']
            image_info = list(outputs.values())[-1]['images'][0] # 粗略取最后一个节点的输出
            img_bytes = self.fetch_image(image_info['filename'], image_info['subfolder'], image_info['type'])
            
            final_img = Image.open(io.BytesIO(img_bytes))
            result_path = f"{OUTPUT_DIR}{task_id}_{self.worker_id}.png"
            final_img.save(result_path)
            
            # 8. 回写状态
            r.set(f"{STATUS_PREFIX}{task_id}", json.dumps({"status": "DONE", "msg": f"生成成功 ({self.worker_id})", "result_path": result_path}))
            r.expire(f"{STATUS_PREFIX}{task_id}", 86400)
            print(f"[{self.worker_id}] 🎉 任务 [{task_id}] 完成！")

        except Exception as e:
            print(f"[{self.worker_id}] ❌ 任务 [{task_id}] 失败: {e}")
            r.set(f"{STATUS_PREFIX}{task_id}", json.dumps({"status": "ERROR", "msg": f"节点 {self.worker_id} 报错: {str(e)}"}))

    def run(self):
        print(f"🚀 Worker [{self.worker_id}] 启动，正在监听队列...")
        if not os.path.exists(OUTPUT_DIR): os.makedirs(OUTPUT_DIR)
        
        while True:
            # 阻塞读取
            task = r.brpop(QUEUE_NAME, timeout=0) 
            if task:
                task_data = json.loads(task[1])
                self.process_task(task_data['task_id'], task_data['prompt'], task_data['image_path'])

if __name__ == "__main__":
    parser = argparse.ArgumentParser(description='启动分布式生图 Worker')
    parser.add_argument('--id', type=str, required=True, help='Worker 的名称标识 (如 Local_4060)')
    parser.add_argument('--url', type=str, required=True, help='ComfyUI 的地址 (如 127.0.0.1:8188)')
    args = parser.parse_args()

    worker = ComfyWorker(args.id, args.url)
    worker.run()