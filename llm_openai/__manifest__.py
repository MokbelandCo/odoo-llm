{
    "name": "OpenAI LLM Integration",
    "summary": "OpenAI provider integration for LLM module",
    "description": """
        Implements OpenAI provider service for the LLM integration module.
        Supports GPT models for chat, embedding, and speech-to-text capabilities.
    """,
    "author": "Apexive Solutions LLC",
    "website": "https://github.com/apexive/odoo-llm",
    "category": "Technical",
    "version": "17.0.1.17.0",  # Last updated: commit 8b83a80be (2026-12-30)
    "depends": ["llm", "llm_tool", "llm_training", "mh_web_tour"],
    "external_dependencies": {
        "python": ["openai"],
    },
    "data": [
        "data/llm_publisher.xml",
        "views/llm_model_views.xml",
    ],
    "assets": {
        "web.assets_tests": [
            "llm_openai/static/tests/tours/**/*",
        ],
    },
    "images": [
        "static/description/banner.jpeg",
    ],
    "license": "LGPL-3",
    "installable": True,
}
