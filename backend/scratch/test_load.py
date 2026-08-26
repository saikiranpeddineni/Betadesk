from app.config import MODELS_DIR
from app.ai.model import SignalModel
print("MODELS_DIR:", MODELS_DIR)
model = SignalModel(MODELS_DIR)
print("Model loaded:", model._model is not None)
