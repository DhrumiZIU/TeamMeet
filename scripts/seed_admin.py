"""
scripts/seed_admin.py
Stand-alone script to create the first admin user.
Usage: python scripts/seed_admin.py --username admin --password "YourP@ss!" --email admin@co.com
"""
import asyncio, argparse, os, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

async def seed(username, password, email):
    from app.db.session import init_db, AsyncSessionLocal
    from app.db.models import User, RoleEnum
    from app.core.security.auth import hash_password, validate_password_policy
    from sqlalchemy import select

    errs = validate_password_policy(password)
    if errs:
        print("Password policy violations:", errs); sys.exit(1)

    await init_db()
    async with AsyncSessionLocal() as db:
        r = await db.execute(select(User).where(User.username == username))
        if r.scalar_one_or_none():
            print(f"User '{username}' already exists."); return
        db.add(User(
            username=username, email=email, full_name="Admin",
            hashed_password=hash_password(password),
            role=RoleEnum.admin, voice_registered=True, enrollment_step=6
        ))
        await db.commit()
        print(f"Admin '{username}' created successfully.")


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("--username", default="admin")
    p.add_argument("--password", required=True)
    p.add_argument("--email",    default="admin@company.local")
    args = p.parse_args()
    asyncio.run(seed(args.username, args.password, args.email))
