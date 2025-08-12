# app.py

import os
import re
import json
import secrets
import socket
import tempfile
import multiprocessing
import importlib.util
from pathlib import Path
from flask import Flask, request, jsonify, abort
from flask_cors import CORS
from dotenv import load_dotenv
import requests
import google.generativeai as genai
from waitress import serve

# --- Configuration ---
load_dotenv()
app = Flask(__name__)
CORS(app)
RUNNING_APIS = {}

# Configure Gemini API
try:
    genai.configure(api_key=os.getenv("GOOGLE_API_KEY"))
except Exception as e:
    print(f"🔴 Critical Error: Failed to configure Gemini API. Please check your GOOGLE_API_KEY. Details: {e}")


# --- Helper function for AI Self-Healing ---
def self_heal_json(broken_json_string: str, model) -> dict:
    print("⚠️ AI returned malformed JSON. Attempting self-repair...")
    prompt = f"The following text is a malformed JSON object. Please fix any syntax errors (e.g., trailing commas, incorrect quoting) and return only the valid JSON object. Do not add any explanatory text or markdown.\n\nMalformed JSON:\n```{broken_json_string}```\n\nCorrected JSON:"
    try:
        response = model.generate_content(prompt)
        repaired_text = response.text.strip().replace("```json", "").replace("```", "")
        return json.loads(repaired_text)
    except Exception as e:
        print(f"🔴 Self-repair failed. Final AI response was:\n{response.text}")
        abort(500, description=f"AI self-repair failed: {e}")


# --- GitHub Fetching Logic ---
def get_github_headers():
    headers = {'Accept': 'application/vnd.github.v3+json'}
    token = os.getenv('GITHUB_TOKEN')
    if token: headers['Authorization'] = f"token {token}"
    return headers


def parse_github_url(url: str):
    pattern = r"https://github\.com/([^/]+)/([^/]+)(?:/tree/[^/]+/(.*))?"
    match = re.match(pattern, url)
    if not match: return None
    user, repo, path = match.groups()
    return user, repo, path or ''


def fetch_repo_contents(user: str, repo: str, path: str = '') -> dict:
    api_url = f"https://api.github.com/repos/{user}/{repo}/contents/{path}"
    response = requests.get(api_url, headers=get_github_headers())
    response.raise_for_status()
    contents, codebase = response.json(), {}
    parsable_extensions = ('.py', '.js', '.ts', '.go', '.rb', '.java', '.php')
    for item in contents:
        if item['type'] == 'dir':
            codebase.update(fetch_repo_contents(user, repo, item['path']))
        elif item['type'] == 'file' and item['name'].endswith(parsable_extensions):
            file_content_response = requests.get(item['download_url'], headers=get_github_headers())
            file_content_response.raise_for_status()
            codebase[item['path']] = file_content_response.text
    return codebase


# --- AI Logic with Self-Healing ---
def get_ai_comprehension(codebase: dict) -> dict:
    model = genai.GenerativeModel('gemini-1.5-flash')
    formatted_code = ""
    for path, code in codebase.items(): formatted_code += f"--- FILE: {path} ---\n```{code}```\n\n"
    prompt = "You are a senior software engineer conducting a code audit... Return your analysis as a single, clean JSON object..."
    response = model.generate_content(prompt)
    cleaned_text = response.text.strip().replace("```json", "").replace("```", "")
    try:
        return json.loads(cleaned_text)
    except json.JSONDecodeError:
        return self_heal_json(cleaned_text, model)


def get_ai_design(manifest: dict) -> dict:
    model = genai.GenerativeModel('gemini-1.5-flash')
    manifest_str = json.dumps(manifest, indent=2)
    prompt = f"""
    You are an expert API architect... design a complete RESTful API blueprint...
    Example Output Structure:
    {{
      "api_blueprint": [
        {{
          "method": "GET", "path": "/users/<user_id>", "security_needed": true, "description": "...",
          "function": {{ "name": "get_user", "file": "src/users.py", "parameters": [...] }}
        }}
      ]
    }}
    --- START OF FUNCTION MANIFEST ---
    {manifest_str}
    --- END OF FUNCTION MANIFEST ---
    Return only the JSON object.
    """
    response = model.generate_content(prompt)
    cleaned_text = response.text.strip().replace("```json", "").replace("```", "")
    try:
        return json.loads(cleaned_text)
    except json.JSONDecodeError:
        return self_heal_json(cleaned_text, model)


# --- API Generation & Deployment Logic ---
def find_free_port():
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(('', 0));
        return s.getsockname()[1]


def generate_api_key():
    return f"sk-{secrets.token_urlsafe(24)}"


def generate_flask_app_code(blueprint: list, api_key: str, user_code_files: dict) -> str:
    lines = [
        "from flask import Flask, jsonify, request, abort", "from functools import wraps", "import json", "import os",
        "from pathlib import Path"
    ]
    for file_path in user_code_files.keys():
        lines.append(f"import {Path(file_path).stem} as {Path(file_path).stem}_module")
    lines.extend([
        "", "app = Flask(__name__)", f'GENERATED_API_KEY = "{api_key}"', "",
        "def require_api_key(f):", "    @wraps(f)",
        "    def decorated_function(*args, **kwargs):",
        "        if request.headers.get('X-API-Key') and request.headers.get('X-API-Key') == GENERATED_API_KEY:",
        "            return f(*args, **kwargs)", "        else:",
        "            abort(401, description=\"Invalid or missing API Key.\")",
        "    return decorated_function", ""
    ])
    for endpoint in blueprint:
        func_info = endpoint['function']
        func_name, module_name = func_info['name'], f"{Path(func_info['file']).stem}_module"
        decorator = "@require_api_key" if endpoint['security_needed'] else ""
        path_params = re.findall(r'<([^>]+)>', endpoint['path'])
        lines.extend([f"@app.route('{endpoint['path']}', methods=['{endpoint['method']}'])"])
        if decorator: lines.append(decorator)
        lines.append(f"def handle_{func_name}({', '.join(path_params)}):")
        lines.append("    try:")
        func_call_args_list = []
        if endpoint['method'] in ['POST', 'PUT', 'PATCH']:
            lines.append("        data = request.get_json()")
            for p in func_info['parameters']:
                param_name = p['name']
                if param_name not in path_params: lines.append(f"        {param_name} = data.get('{param_name}')")
                func_call_args_list.append(f"{param_name}={param_name}")
        else:
            for p in func_info['parameters']: func_call_args_list.append(f"{p['name']}={p['name']}")
        func_call_args = ", ".join(func_call_args_list)
        lines.append(f"        result = {module_name}.{func_name}({func_call_args})")
        lines.extend(["        try:", "            return jsonify(result)", "        except TypeError:",
                      "            return str(result)"])
        lines.extend(["    except Exception as e:", "        return jsonify({\"error\": str(e)}), 500", ""])
    return "\n".join(lines)


def run_api_process(app_module_name: str, port: int, cwd: str):
    try:
        import sys
        sys.path.insert(0, cwd);
        os.chdir(cwd)
        spec = importlib.util.spec_from_file_location(app_module_name, f"{app_module_name}.py")
        generated_module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(generated_module)
        print(f"🚀 Launching generated API on http://127.0.0.1:{port} with waitress...")
        serve(generated_module.app, host='127.0.0.1', port=port)
    except Exception as e:
        print(f"🔴 Error in subprocess: {e}")


# --- API Endpoints ---
@app.route('/comprehend', methods=['POST'])
def comprehend_code_endpoint():
    data = request.get_json();
    codebase = {}
    if 'github_url' in data:
        user, repo, path = parse_github_url(data['github_url'])
        codebase = fetch_repo_contents(user, repo, path)
    elif 'code' in data:
        codebase['main.py'] = data['code']
    else:
        abort(400)
    return jsonify(get_ai_comprehension(codebase))


# 🟢 FINAL POLISHED /design ENDPOINT 🟢
@app.route('/design', methods=['POST'])
def design_api_endpoint():
    manifest = request.get_json()
    ai_response = get_ai_design(manifest)

    # Defensively find the blueprint list, whether it's wrapped or not
    if isinstance(ai_response, list):
        return jsonify(ai_response)
    elif isinstance(ai_response, dict):
        return jsonify(ai_response.get("api_blueprint", []))
    else:
        return jsonify([])  # Return empty list if format is unexpected


@app.route('/deploy', methods=['POST'])
def deploy_api_endpoint():
    data = request.get_json()
    if not data or 'api_blueprint' not in data or 'codebase' not in data:
        abort(400, description="Request must include 'api_blueprint' and 'codebase'.")
    api_blueprint = data['api_blueprint']
    codebase = data['codebase']
    if not isinstance(api_blueprint, list):
        abort(400, description="Invalid 'api_blueprint' format. Expected a list.")
    session_id = secrets.token_hex(8)
    temp_dir = Path(tempfile.gettempdir()) / f"api_session_{session_id}"
    temp_dir.mkdir()
    for file_path_str, code in codebase.items():
        p = Path(file_path_str);
        (temp_dir / p.parent).mkdir(parents=True, exist_ok=True)
        (temp_dir / p).write_text(code)
    port = find_free_port();
    api_key = generate_api_key()
    app_code = generate_flask_app_code(api_blueprint, api_key, codebase)
    app_module_name = "_api_server"
    (temp_dir / f"{app_module_name}.py").write_text(app_code)
    process = multiprocessing.Process(target=run_api_process, args=(app_module_name, port, str(temp_dir)))
    process.start()
    RUNNING_APIS[session_id] = {'process': process, 'port': port, 'api_key': api_key, 'dir': temp_dir}
    live_url = f"http://127.0.0.1:{port}"
    print(f"✅ Deployed new API. Session: {session_id}, URL: {live_url}")
    return jsonify({
        "message": "API deployed successfully!", "session_id": session_id,
        "live_url": live_url, "api_key": api_key if any(e['security_needed'] for e in api_blueprint) else None
    })


# --- Run the Main App ---
if __name__ == '__main__':
    multiprocessing.freeze_support()
    app.run(debug=True, port=5001)