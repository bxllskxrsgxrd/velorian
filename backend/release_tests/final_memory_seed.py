"""One additional own-project marker in the disposable acceptance DB."""
import json
from sqlalchemy import select
from app.core.database import SessionLocal
from app.core.models import User, Project, Conversation, StructuredMemoryItem
with SessionLocal() as db:
    user=db.scalar(select(User).where(User.login=='alpha02'))
    p=Project(user_id=user.id,name='Second own Memory project');db.add(p);db.flush()
    c=Conversation(user_id=user.id,title='Second own project conversation',project_id=p.id);db.add(c);db.flush()
    db.add(StructuredMemoryItem(user_id=user.id,scope='project',project_id=p.id,category='project',name='goal',value='Private project fact 22'))
    db.commit();print(json.dumps({'project':p.id,'scoped':c.id}))
