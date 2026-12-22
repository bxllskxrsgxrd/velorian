"""Seed ONLY a fresh disposable PR.6.1 database with existing models."""
import json
from uuid import uuid4
from app.core.database import SessionLocal, init_database
from app.core.models import User, Project, Conversation, Message, StructuredMemoryItem
from app.auth.auth import hash_password
from app.knowledge.knowledge import ensure_default_approaches
init_database()
rows=[]
with SessionLocal() as db:
    assert db.query(User).count()==0, 'Seed requires an empty synthetic database'
    password=hash_password('synthetic-password')
    for i in range(15):
        user=User(login=f'alpha{i:02}',email=f'alpha{i:02}@example.invalid',password_hash=password,
            role='owner' if i==0 else 'admin' if i==1 else 'user')
        db.add(user);db.flush();ensure_default_approaches(db,user.id)
        project=Project(user_id=user.id,name=f'Project {i:02}');db.add(project);db.flush()
        ordinary=Conversation(user_id=user.id,title=f'Ordinary {i:02}')
        scoped=Conversation(user_id=user.id,title=f'Project chat {i:02}',project_id=project.id)
        db.add_all([ordinary,scoped]);db.flush()
        db.add(StructuredMemoryItem(user_id=user.id,scope='global',category='preferences',name='language',value='Global synthetic language'))
        db.add(StructuredMemoryItem(user_id=user.id,scope='project',project_id=project.id,category='project',name='goal',value=f'Private project fact {i:02}'))
        if i==0:
            for n in range(200):db.add(Message(conversation_id=ordinary.id,role='user' if n%2==0 else 'assistant',content=f'History {n} '+('synthetic '*50),status='done'))
        rows.append(dict(user=user.id,login=user.login,project=project.id,ordinary=ordinary.id,scoped=scoped.id))
    db.commit()
print(json.dumps(rows))
