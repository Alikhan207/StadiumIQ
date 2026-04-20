import os
from typing import Any, Dict
try:
    from google import genai
    from pydantic import BaseModel
except ImportError:
    genai = None

class GeminiService:
    def __init__(self):
        self.api_key = os.environ.get("GEMINI_API_KEY")
        self.client = genai.Client(api_key=self.api_key) if self.api_key and genai else None

    def narrate_crowd_state(self, state: Dict[str, Any]) -> str:
        if not self.client:
            return "Gemini integration inactive: GEMINI_API_KEY not provided."
        
        prompt = f"""
        You are an AI stadium operations assistant at an Indian cricket match. 
        Given the following state data, provide a 2 sentence situation report for the ground commander.
        Keep it professional, tactical, and focused on crowd management. Be concise.
        State: {state}
        """
        try:
            response = self.client.models.generate_content(
                model='gemini-2.5-flash',
                contents=prompt,
            )
            return response.text
        except Exception as e:
            return f"AI Error: {str(e)}"

    def explain_anomaly(self, anomaly_data: Dict[str, Any]) -> str:
        if not self.client:
            return "Gemini integration inactive: GEMINI_API_KEY not provided."
            
        prompt = f"""
        You are an AI stadium operations assistant. An anomaly just occurred. 
        Briefly explain the likely cause and recommend 1 immediate action.
        Data: {anomaly_data}
        """
        try:
            response = self.client.models.generate_content(
                model='gemini-2.5-flash',
                contents=prompt,
            )
            return response.text
        except Exception as e:
            return f"AI Error: {str(e)}"
