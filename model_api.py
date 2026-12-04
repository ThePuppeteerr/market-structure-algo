"""FastAPI service for saved market-structure model artifacts."""

import os
import re
from pathlib import Path
from typing import Dict, List, Optional

import joblib
import pandas as pd
from fastapi import FastAPI, HTTPException
from pydantic import BaseModel

from market_structure_model import (
    DEFAULT_MODEL_DIR,
    TIMEFRAME_MINUTES,
    normalize_bars,
    predict_latest,
    timeframe_delta,
)


class Bar(BaseModel):
    timestamp: str
    open: float
    high: float
    low: float
    close: float
    volume: float


class PredictionRequest(BaseModel):
    bars: Dict[str, List[Bar]]


def create_app(model_dir: Optional[Path] = None) -> FastAPI:
    if model_dir is None:
        model_dir = Path(os.environ.get("MODEL_DIR", str(DEFAULT_MODEL_DIR)))
    else:
        model_dir = Path(model_dir)
    app = FastAPI(title="Market Structure Model API", version="0.1.0")
    loaded_models = {}

    @app.get("/health")
    def health():
        return {"status": "ok"}

    @app.post("/predict/{symbol}/{timeframe}")
    def predict(symbol: str, timeframe: str, request: PredictionRequest):
        if not re.fullmatch(r"[A-Za-z0-9._-]+", symbol):
            raise HTTPException(status_code=400, detail="invalid symbol")
        if timeframe not in TIMEFRAME_MINUTES:
            raise HTTPException(status_code=400, detail="unsupported timeframe")
        path = Path(model_dir) / f"{symbol}_{timeframe}.joblib"
        if not path.is_file():
            raise HTTPException(status_code=404, detail=f"model not found: {symbol} {timeframe}")
        if timeframe not in request.bars:
            raise HTTPException(status_code=422, detail=f"missing {timeframe} base bars")

        bars_by_timeframe = {}
        now = pd.Timestamp.now(tz="UTC")
        for context_timeframe, rows in request.bars.items():
            if context_timeframe not in TIMEFRAME_MINUTES:
                raise HTTPException(status_code=422, detail=f"unsupported timeframe: {context_timeframe}")
            try:
                frame = normalize_bars(
                    pd.DataFrame([row.model_dump() for row in rows]).assign(
                        timestamp=lambda data: pd.to_datetime(data["timestamp"], utc=True, errors="coerce")
                    )
                )
            except (TypeError, ValueError) as exc:
                raise HTTPException(status_code=422, detail=str(exc)) from exc
            frame = frame.loc[frame.index + timeframe_delta(context_timeframe) <= now]
            if frame.empty:
                raise HTTPException(
                    status_code=422,
                    detail=f"no fully closed {context_timeframe} bars were supplied",
                )
            bars_by_timeframe[context_timeframe] = frame

        try:
            if path not in loaded_models:
                loaded_models[path] = joblib.load(path)
            artifact = loaded_models[path]
            if artifact.get("symbol") != symbol or artifact.get("timeframe") != timeframe:
                raise HTTPException(status_code=409, detail="model artifact identity does not match request")
            return predict_latest(artifact, bars_by_timeframe)
        except HTTPException:
            raise
        except (KeyError, ValueError) as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    return app


app = create_app()
