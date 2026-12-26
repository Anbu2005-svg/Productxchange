"""
Step 7e — Recommendation model loader stub (JSON-only; pickle removed for safety).
Lowest priority in the build order — needs weeks of real search/view/favorite/
buy interaction data to be worth anything. Log interactions from day one
(see log_interaction below) even before this model exists, so training data
is ready when you get here.
"""
import json
import os
import logging

logger = logging.getLogger(__name__)

MODEL_PATH = os.getenv("RECOMMENDATION_MODEL_PATH", "/app/ai/models/recommendation_model.json")
_model = None


def log_interaction(db, user_id: int, product_id: int, interaction_type: str):
    """
    interaction_type: one of "search" | "view" | "favorite" | "chat" | "buy" | "rent" | "exchange"
    Write to a simple interactions table (add via migration) — this is the training
    data for LightFM later. Keep this call cheap and non-blocking (fire-and-forget
    or push to a queue) since it's on the hot path of every product view.
    """
    pass  # implement once the `interactions` table exists


def get_recommendations(user_id: int, top_n: int = 10) -> list[int]:
    global _model
    if _model is None:
        if not os.path.exists(MODEL_PATH) or not os.path.isfile(MODEL_PATH):
            return []  # no model trained yet — UI should hide the "Recommended for you" section
        try:
            with open(MODEL_PATH, "r", encoding="utf-8") as f:
                data = json.load(f)
            if not isinstance(data, dict):
                raise ValueError("Recommendation model JSON must be an object")
            _model = data
        except Exception as e:
            logger.error("Failed to safely load recommendation model: %s", e)
            return []
    # Replace with real prediction logic against your user/item id mappings.
    return []

