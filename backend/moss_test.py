import os
import asyncio
from dotenv import load_dotenv
from moss import MossClient, QueryOptions

load_dotenv(os.path.join(os.path.dirname(__file__), ".env"))

async def main():
    project_id = os.getenv("MOSS_PROJECT_ID")
    project_key = os.getenv("MOSS_PROJECT_KEY")

    if not project_id or not project_key:
        print("MOSS credentials missing!")
        return

    client = MossClient(project_id, project_key)

    print("Connecting to MOSS...")

    await client.load_index("agent-memory-context")

    print("MOSS connected successfully!")

    results = await client.query(
        "agent-memory-context",
        "how do I add a teammate",
        QueryOptions(top_k=3)
    )

    for doc in results.docs:
        print(doc.text)

asyncio.run(main())