def handler(event, context):
    name = event.get("name", "world") if isinstance(event, dict) else "world"
    print(f"hello {name} from a real Rime container")
    return {"message": f"hello {name}", "request_id": context["request_id"]}
