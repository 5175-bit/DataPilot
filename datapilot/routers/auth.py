"""认证与角色信息接口（analyst / manager）。"""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field
from sqlmodel import Session, select

from ..auth import current_user, issue_token, verify_password
from ..db import get_session
from ..models import User

router = APIRouter(prefix="/api/auth", tags=["auth"])


class LoginInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    username: str = Field(min_length=1, max_length=64)
    password: str = Field(min_length=1, max_length=128)


def user_public(user: User) -> dict:
    return {"id": user.id, "username": user.username, "display_name": user.display_name, "role": user.role}


@router.post("/login")
def login(payload: LoginInput, request: Request, db: Session = Depends(get_session)):
    user = db.exec(select(User).where(User.username == payload.username)).first()
    if not user or not user.active or not verify_password(payload.password, user.password_hash):
        raise HTTPException(status_code=401, detail="用户名或密码错误")
    s = request.app.state.settings
    return {"access_token": issue_token(user, s.jwt_secret, s.jwt_expire_hours), "token_type": "bearer", "user": user_public(user)}


@router.get("/me")
def me(user: User = Depends(current_user)):
    return user_public(user)
