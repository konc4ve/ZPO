from datetime import datetime, timedelta, timezone
from typing import List, Optional

from fastapi import Depends, FastAPI, Header, HTTPException
import httpx
import jwt  # pip install pyjwt
from pydantic import BaseModel

app = FastAPI(title="User Service", version="1.0.0")

# Настройки JWT для Задания 2
SECRET_KEY = "change-this-secret-key-in-env"
ALGORITHM = "HS256"
ACCESS_TOKEN_EXPIRE_MINUTES = 60


# Модели данных (Pydantic)
class UserBase(BaseModel):
    name: str
    email: str
    age: Optional[int] = None


class UserCreate(UserBase):
    pass


class User(UserBase):
    id: int
    created_at: datetime
    is_active: bool = True


class Notification(BaseModel):
    user_id: int
    email: str
    message: str


class AuthRequest(BaseModel):
    email: str
    password: str


class TokenResponse(BaseModel):
    access_token: str
    token_type: str = "bearer"


# Хранилища в оперативной памяти
users_db: dict[int, User] = {}
next_user_id: int = 1
auth_users_db: dict[str, dict] = {}


def create_access_token(data: dict, expires_delta: Optional[timedelta] = None) -> str:
    to_encode = data.copy()
    expire = datetime.now(timezone.utc) + (
        expires_delta or timedelta(minutes=ACCESS_TOKEN_EXPIRE_MINUTES)
    )
    to_encode.update({"exp": expire})
    return jwt.encode(to_encode, SECRET_KEY, algorithm=ALGORITHM)


async def get_current_user(authorization: Optional[str] = Header(default=None)) -> dict:
    # Проверяем заголовок Authorization: Bearer <token>
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(
            status_code=401,
            detail="Missing or invalid Authorization header",
        )

    token = authorization.removeprefix("Bearer ").strip()
    try:
        payload = jwt.decode(token, SECRET_KEY, algorithms=[ALGORITHM])
        email: Optional[str] = payload.get("sub")
        if not email or email not in auth_users_db:
            raise HTTPException(status_code=401, detail="Invalid token")
        return auth_users_db[email]
    except jwt.PyJWTError:
        raise HTTPException(status_code=401, detail="Invalid or expired token")


# Корневой эндпоинт
@app.get("/")
async def root():
    return {"message": "User Service is running!", "docs": "/docs"}


# Health check
@app.get("/health")
async def health_check():
    return {"status": "healthy", "timestamp": datetime.now().isoformat()}


# Регистрация и вход по JWT (Задание 2)
@app.post("/signup", response_model=TokenResponse, status_code=201)
async def signup(payload: AuthRequest):
    if payload.email in auth_users_db:
        raise HTTPException(status_code=400, detail="Account already exists")

    auth_users_db[payload.email] = {
        "email": payload.email,
        "password": payload.password,
    }
    token = create_access_token({"sub": payload.email})
    return {"access_token": token, "token_type": "bearer"}


@app.post("/login", response_model=TokenResponse)
async def login(payload: AuthRequest):
    user = auth_users_db.get(payload.email)
    if not user or user["password"] != payload.password:
        raise HTTPException(status_code=401, detail="Invalid email or password")

    token = create_access_token({"sub": payload.email})
    return {"access_token": token, "token_type": "bearer"}


# Создание пользователя + отправка уведомления во внешний сервис
@app.post("/users/", response_model=User, status_code=201)
async def create_user(user: UserCreate):
    global next_user_id
    # Проверка уникальности email
    for existing_user in users_db.values():
        if existing_user.email == user.email:
            raise HTTPException(status_code=400, detail="Email already registered")

    new_user = User(
        id=next_user_id,
        name=user.name,
        email=user.email,
        age=user.age,
        created_at=datetime.now(),
        is_active=True,
    )
    users_db[next_user_id] = new_user
    next_user_id += 1

    # Интеграция с Notification Service
    async with httpx.AsyncClient() as client:
        try:
            notification = Notification(
                user_id=new_user.id,
                email=new_user.email,
                message=f"Welcome, {new_user.name}!",
            )
            response = await client.post(
                "http://127.0.0.1:8001/notify/",
                json=notification.model_dump(),
                timeout=5.0,
            )
            response.raise_for_status()
        except (httpx.RequestError, httpx.HTTPStatusError) as e:
            print(f"Failed to send notification for user {new_user.id}: {e}")

    return new_user


# Получение списка всех пользователей + фильтрация по min_age (Задание 1)
@app.get("/users/", response_model=List[User])
async def get_users(
    skip: int = 0,
    limit: int = 10,
    min_age: Optional[int] = None,
):
    users_list = list(users_db.values())
    if min_age is not None:
        users_list = [
            u for u in users_list
            if u.age is not None and u.age > min_age
        ]
    return users_list[skip : skip + limit]


# Получение пользователя по ID
@app.get("/users/{user_id}", response_model=User)
async def get_user(user_id: int):
    if user_id not in users_db:
        raise HTTPException(status_code=404, detail="User not found")
    return users_db[user_id]


# Получение постов пользователя из внешнего API (Задание 3)
@app.get("/users/{user_id}/posts")
async def get_user_posts(user_id: int):
    url = "https://jsonplaceholder.typicode.com/posts"
    async with httpx.AsyncClient(timeout=5.0) as client:
        try:
            response = await client.get(url, params={"userId": user_id})
            response.raise_for_status()
            return response.json()
        except httpx.HTTPStatusError as exc:
            raise HTTPException(
                status_code=502,
                detail=(
                    f"External posts API error: "
                    f"{exc.response.status_code} for user {user_id}"
                ),
            )
        except httpx.RequestError as exc:
            raise HTTPException(
                status_code=503,
                detail=f"External posts API unreachable: {exc}",
            )


# Обновление пользователя (защищено JWT-токеном)
@app.put("/users/{user_id}", response_model=User)
async def update_user(
    user_id: int,
    user: UserCreate,
    current_user: dict = Depends(get_current_user),
):
    if user_id not in users_db:
        raise HTTPException(status_code=404, detail="User not found")

    updated_user = users_db[user_id]
    updated_user.name = user.name
    updated_user.email = user.email
    updated_user.age = user.age
    return updated_user


# Удаление пользователя (защищено JWT-токеном)
@app.delete("/users/{user_id}")
async def delete_user(
    user_id: int,
    current_user: dict = Depends(get_current_user),
):
    if user_id not in users_db:
        raise HTTPException(status_code=404, detail="User not found")

    del users_db[user_id]
    return {"message": f"User {user_id} deleted successfully"}