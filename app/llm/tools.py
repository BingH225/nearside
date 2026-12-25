from dataclasses import dataclass

from app.llm.deepseek import Tool


@dataclass(frozen=True)
class ToolSpec:
    name: str
    description: str
    properties: dict[str, dict]
    required: tuple[str, ...]

    def schema(self) -> Tool:
        return {
            "type": "function", "function": {
                "name": self.name, "description": self.description,
                "parameters": {
                    "type": "object", "properties": self.properties,
                    "required": list(self.required), "additionalProperties": False,
                },
            },
        }

    def validate(self, arguments: dict) -> None:
        if arguments.keys() - self.properties.keys() or set(self.required) - arguments.keys():
            raise ValueError("工具参数缺失或包含未知字段")
        for key, value in arguments.items():
            field = self.properties[key]
            expected = {"string": str, "integer": int}[field["type"]]
            if type(value) is not expected or (expected is str and not value.strip()):
                raise ValueError(f"参数 {key} 的类型或内容无效")
            if "enum" in field and value not in field["enum"]:
                raise ValueError(f"参数 {key} 的取值无效")
            if expected is int and not 1 <= value <= 2**63 - 1:
                raise ValueError(f"参数 {key} 超出范围")
