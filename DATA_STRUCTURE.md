# 数据存储结构与API说明文档

## 项目概述
这是一个基于Redis和Gradio的企业级异步AI资产管线系统，支持用户注册登录、任务提交、状态查询和自动推送。

## 数据存储结构 (Redis)

### 用户账户存储
- **Key**: `user:{username}` (Redis Hash)
- **用途**: 存储用户账户信息
- **字段**:
  - `password`: SHA256哈希后的密码
- **示例**:
  ```
  HSET user:alice password abc123...
  ```

### 用户任务列表
- **Key**: `user_tasks:{username}` (Redis ZSet)
- **用途**: 存储用户提交的任务展示ID，按提交时间排序
- **成员**: 任务展示ID (display_id = 自增ID + 时间戳)
- **分数**: 提交时间戳 (time.time())
- **操作**:
  - 添加任务: `ZADD user_tasks:alice {display_id: timestamp}`
  - 获取任务: `ZREVRANGE user_tasks:alice 0 -1` (最新在前)
- **为什么用ZSet**: 支持按时间排序，高效添加和查询

### 用户任务映射表
- **Key**: `user_task_map:{username}` (Redis Hash)
- **用途**: 将前端 `display_id` 映射回内部 `task_id`
- **字段**:
  - `display_id` => `task_id`
- **示例**:
  ```
  HSET user_task_map:alice "1-1680000000" "abc12345"
  ```

### 用户任务序列计数器
- **Key**: `user_task_seq:{username}` (Redis String, 自增)
- **用途**: 为每个用户生成任务编号，避免冲突
- **操作**:
  - `INCR user_task_seq:alice`


### 任务状态存储
- **Key**: `task_status:{task_id}` (Redis String)
- **用途**: 存储任务执行状态和结果
- **值**: JSON字符串
- **JSON结构**:
  ```json
  {
    "status": "PENDING|PROCESSING|DONE|ERROR",
    "msg": "状态描述",
    "result_path": "结果图片路径 (仅DONE状态)"
  }
  ```
- **示例**:
  ```
  SET task_status:abc12345 {"status": "DONE", "msg": "生成成功", "result_path": "./results/abc12345.png"}
  ```

### 任务队列
- **Key**: `comfyui_tasks` (Redis List)
- **用途**: 异步任务队列，由worker消费
- **值**: JSON字符串
- **JSON结构**:
  ```json
  {
    "task_id": "唯一任务ID",
    "prompt": "用户输入的提示",
    "image_path": "上传图片路径",
    "username": "提交用户"
  }
  ```

## API功能说明

### 用户管理
- **注册**: `register_user(username, password)` - 创建新用户账户
- **登录**: `login_user(username, password)` -> (bool, msg) - 验证用户登录

### 任务管理
- **提交任务**: `submit_task(prompt, image, username)` - 提交AI生成任务
- **查询状态**: `check_status(task_id)` - 查询任务执行状态
- **用户任务查询**: `check_user_task_status(username, task_id)` - 用户查询自己的任务
- **获取用户任务列表**: `get_user_task_statuses(username)` -> (status_text, task_list) - 获取用户所有任务状态

### 前端界面
- **标签页**:
  - 登录/注册: 用户账户管理
  - 提交任务: 上传图片和提示，提交生成任务
  - 我的任务: 查看任务状态，选择任务查询结果

### 数据流
1. 用户注册/登录 -> Redis存储用户数据
2. 提交任务 -> 写入队列和用户任务列表，设置初始状态
3. Worker处理 -> 更新任务状态
4. 用户查询 -> 从Redis获取状态和结果

## 维护说明
- **Redis连接**: 默认localhost:6379，decode_responses=True
- **文件存储**: 上传图片存储在./uploads/，结果在./results/
- **错误处理**: 包含数据迁移逻辑（Set到ZSet）
- **扩展**: 可添加更多用户字段或任务属性

## 版本历史
- v1.0: 基础异步任务系统
- v1.1: 添加用户系统和自动推送
- v1.2: 任务按时间排序，优化查询界面