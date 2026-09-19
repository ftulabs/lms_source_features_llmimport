import json
import requests
import os
from typing import Optional
from fastapi import FastAPI, HTTPException, Response
from pydantic import BaseModel

# --- 1. CẤU TRÚC DỮ LIỆU ---
class QuestionRequest(BaseModel):
    raw_text: str

# --- 2. HÀM GỌI AI & XỬ LÝ LOGIC ---
# --- 2. HÀM GỌI AI & XỬ LÝ LOGIC ---
def generate_moodle_xml(prompt: str) -> Optional[str]:
    # Ép cứng giá trị mặc định chuẩn của anh Minh luôn phòng hờ file .env bị tịt
    # Xóa dòng os.getenv cũ đi, thay bằng dòng ép cứng này:
    # Sửa port thành 8085
    url = "http://llm-server.internal:8085/v1/chat/completions"
    
    # Ép cứng đúng cái tên model "unsloth" này vào
    model_name = "qwen3.6-27b-nvfp4-unsloth"
    
    payload = {
        "model": model_name,
        "messages": [
            {
                "role": "system",
                "content": "You are a data extractor. Output ONLY a valid JSON array. Do not output XML or markdown."
            },
            {
                "role": "user",
                "content": "Câu 1: Thủ đô VN?\nA. Paris\n**B. Hà Nội**"
            },
            {
                "role": "assistant",
                "content": "[\n  {\n    \"title\": \"Câu 1\",\n    \"content\": \"Thủ đô VN?\",\n    \"answers\": [\n      {\"text\": \"A. Paris\", \"fraction\": 0},\n      {\"text\": \"B. Hà Nội\", \"fraction\": 100}\n    ]\n  }\n]"
            },
            {
                "role": "user",
                "content": prompt
            }
        ],
        "temperature": 0.1,
        "max_tokens": 8192
    }

    try:
        response = requests.post(url, json=payload, timeout=300)
        
        if response.status_code == 200:
            data = response.json()
            raw_content = data["choices"][0]["message"]["content"]
            
            json_str = raw_content.replace("```json", "").replace("```", "").strip()
            
            try:
                questions_data = json.loads(json_str)
            except json.JSONDecodeError:
                return f"AI_ERROR: {raw_content}"
                
            xml_parts = ["<quiz>"]
            for q in questions_data:
                xml_parts.append('  <question type="multichoice">')
                xml_parts.append(f'    <name><text><![CDATA[{q.get("title", "Câu hỏi")}]]></text></name>')
                xml_parts.append(f'    <questiontext format="html"><text><![CDATA[{q.get("content", "")}]]></text></questiontext>')
                
                for ans in q.get("answers", []):
                    fraction = ans.get("fraction", 0)
                    text = ans.get("text", "")
                    xml_parts.append(f'    <answer fraction="{fraction}"><text><![CDATA[{text}]]></text></answer>')
                    
                xml_parts.append('  </question>')
            xml_parts.append("</quiz>")
            
            return "\n".join(xml_parts)
            
        else:
            # NẾU SERVER AI TỪ CHỐI, IN THẲNG LỖI RA WEB!
            return f"AI_ERROR: Server AI từ chối phục vụ! Code: {response.status_code} - Chi tiết: {response.text}"
            
    except requests.exceptions.RequestException as e:
        # NẾU LỖI DO PYTHON (ĐỨT MẠNG, TIMEOUT), IN RÕ LÝ DO!
        return f"AI_ERROR: Lỗi mạng từ Python - {str(e)}"

# --- 3. KHỞI TẠO API ENDPOINT ---
app = FastAPI(title="Moodle AI XML Service")

@app.post("/api/v1/generate-xml")
def generate_xml_endpoint(request: QuestionRequest):
    """
    Endpoint for Moodle to request XML generation from raw question text.
    """
    xml_result = generate_moodle_xml(request.raw_text)
    
    if not xml_result:
        raise HTTPException(status_code=500, detail="Mất kết nối với AI (Lỗi request).")
        
    # Bắn trực tiếp lỗi lên giao diện web nếu AI không trả về JSON chuẩn
    if xml_result.startswith("AI_ERROR:"):
        raise HTTPException(status_code=500, detail=f"AI trả về không phải JSON chuẩn. Chi tiết: {xml_result}")
    
    return Response(content=xml_result, media_type="application/xml")