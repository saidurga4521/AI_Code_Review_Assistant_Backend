import os
from pathlib import Path
from typing import Optional
from pydantic import Field
from pydantic_settings import BaseSettings,SettingsConfigDict


#1.Find the project root folder
BASE_DIR=Path(__file__).resolve().parent.parent.parent

class Settings(BaseSettings):
  PROJECT_NAME:str = 'AI Code Review & Repository Assistant'
  VERSION: str = "1.0.0"
  API_V1_STR: str = "/api/v1"

  # DATABASE settings
  DATABASE_URL:str =Field(
    default=None
  )

  ## LLM settings
  GEMINI_API_KEY:Optional[str]=Field(default=None)
  ## Webhook settings
  GITHUB_WEBHOOK_SECRET:Optional[str]=Field(default=None)

  ## GitHub App Settings
  GITHUB_APP_ID: Optional[str] = Field(default=None)
  GITHUB_APP_SLUG: Optional[str] = Field(default=None)  # e.g. "ai-code-reviewer-saidurga" (the name in github.com/apps/<slug>)
  GITHUB_PRIVATE_KEY: Optional[str] = Field(default=None)
  GITHUB_CLIENT_ID: Optional[str] = Field(default=None)
  GITHUB_CLIENT_SECRET: Optional[str] = Field(default=None)
  FRONTEND_URL: str = Field(default="http://localhost:5173")

  ##JWT SECRET KEY
  JWT_SECRET_KEY:str=Field(default='09d25e094faa6ca2556c818166b7a9563b93f7099f6f0f4caa6cf63b88e8d3e7')
  ALGORITHM:str ='HS256'
  ACCESS_TOKEN_EXPIRE:int=60*24 #24 hours

  # Tell pydantic to read from the .env
  model_config=SettingsConfigDict(
    env_file=str(BASE_DIR/".env"),
    extra="ignore" # Ignore any extra keys in .env that aren't defined here
  )


settings=Settings()
