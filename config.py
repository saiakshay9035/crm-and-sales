from dotenv import load_dotenv
from pydantic_settings import BaseSettings

load_dotenv()

class Settings(BaseSettings):
    # LLM Settings (Supports Ollama for 100% free local execution, or Groq/Gemini free tiers)
    LLM_PROVIDER: str = "ollama"  # "ollama", "groq", "gemini", or "openai"
    OLLAMA_MODEL: str = "llama3"
    OLLAMA_BASE_URL: str = "http://localhost:11434"
    
    GROQ_API_KEY: str = ""
    GROQ_MODEL: str = "llama3-70b-8192"
    
    OPENAI_API_KEY: str = ""
    
    # Composio API Settings (Managed MCP Gateway: https://connect.composio.dev/mcp)
    COMPOSIO_API_KEY: str = ""

    # Resend API Settings (Live Email Engine)
    RESEND_API_KEY: str = ""
    RESEND_FROM_EMAIL: str = "onboarding@resend.dev"

    # TryCompAI CRM (Comp AI CRM) Settings
    CRM_API_URL: str = "http://localhost:3000/api"
    CRM_API_KEY: str = "your_comp_crm_key"
    NEON_DSN: str = ""

    
    # Firecrawl API Settings (Deep Website Crawling & Email Extraction)
    FIRECRAWL_API_KEY: str = ""

    # Email Outreach Settings (SMTP / Free Mailer)
    EMAIL_PROVIDER: str = "smtp"  # "smtp" or "resend"
    SMTP_SERVER: str = "smtp.gmail.com"
    SMTP_PORT: int = 587
    SMTP_USER: str = "your_email@domain.com"
    SMTP_PASS: str = "your_app_password"
    
    # New settings
    DASHBOARD_AUTH_TOKEN: str = ""
    BUSINESS_ADDRESS: str = ""
    
    # Platform Identity (used in outreach templates)
    SENDER_NAME: str = ""
    COMPANY_NAME: str = ""
    VALUE_PROPOSITION: str = ""

    # Meta WhatsApp Business Cloud API Settings
    WHATSAPP_ACCESS_TOKEN: str = ""
    WHATSAPP_PHONE_NUMBER_ID: str = ""
    WHATSAPP_BUSINESS_ACCOUNT_ID: str = ""

    # Security & Signing Settings
    JWT_SECRET: str = "dev-ephemeral-jwt-secret-change-in-prod"
    ENCRYPTION_KEY: str = ""
    WEBHOOK_SECRET: str = ""

    # 1-Click Google OAuth (Gmail + Google Calendar)
    GOOGLE_CLIENT_ID: str = ""
    GOOGLE_CLIENT_SECRET: str = ""
    GOOGLE_REDIRECT_URI: str = "http://localhost:5050/api/oauth/google/callback"

    # Distributed Worker & Redis Settings
    REDIS_URL: str = "redis://localhost:6379/0"
    EXTERNAL_WORKER_MODE: bool = False

settings = Settings()
