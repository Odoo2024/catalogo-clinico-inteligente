import os
import json
import asyncio
from typing import List, Dict
from google import genai
from google.genai import types

class GeminiService:
    def __init__(self):
        # Lee GEMINI_API_KEY automáticamente de las variables de entorno
        self.client = genai.Client()
        self.model_name = "gemini-2.0-flash"
        
        # Caché en memoria para no gastar cuota en búsquedas repetidas
        self._cache: Dict[str, List[str]] = {}

    def _construir_prompt(self, query_usuario: str, candidatos: List[dict]) -> str:
        lista_texto = "\n".join([
            f"- Código: {c['codigo']} | Descripción: {c['descripcion']}"
            for c in candidatos
        ])
        
        return f"""
        Eres un experto codificador médico del sistema de salud peruano (MINSA).
        El usuario busca: "{query_usuario}".
        
        De la siguiente lista de códigos CIE-10 / CPMS, selecciona SOLAMENTE los 3 más relevantes clínicamente.
        Si ninguno es relevante, devuelve una lista vacía.
        
        Lista de candidatos:
        {lista_texto}
        
        Responde ÚNICAMENTE con un array JSON de strings con los códigos seleccionados.
        Ejemplo de respuesta: ["J02.9", "R50.9"]
        No agregues explicaciones, ni markdown, ni texto adicional.
        """

    async def buscar_con_ia(self, query_usuario: str, candidatos: List[dict]) -> List[str]:
        # 1. Revisar caché
        if query_usuario in self._cache:
            return self._cache[query_usuario]

        if not candidatos:
            return []

        prompt = self._construir_prompt(query_usuario, candidatos)

        try:
            # 2. Llamada a Gemini con Timeout estricto de 3 segundos
            response = await asyncio.wait_for(
                self.client.aio.models.generate_content(
                    model=self.model_name,
                    contents=prompt,
                    config=types.GenerateContentConfig(
                        temperature=0.1,
                        max_output_tokens=100,
                    )
                ),
                timeout=3.0
            )
            
            texto_respuesta = response.text.strip()
            texto_respuesta = texto_respuesta.replace("```json", "").replace("```", "").strip()
            
            codigos = json.loads(texto_respuesta)
            
            if isinstance(codigos, list):
                self._cache[query_usuario] = codigos
                return codigos
            
            return []

        except asyncio.TimeoutError:
            print("⚠️ Gemini tardó demasiado. Usando búsqueda normal.")
            return []
        except Exception as e:
            print(f"⚠️ Error en Gemini: {e}. Usando búsqueda normal.")
            return []