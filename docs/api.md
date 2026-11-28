# OCR 接口与调用方约定

维护入口见 [AGENTS.md](../AGENTS.md)。服务仅监听本机 `127.0.0.1:17898`。

## 请求与响应

`POST /ocr`：

```json
{"image":"data:image/png;base64,...","length":5}
```

`image` 也接受裸 base64。`length` 省略即 4，合法范围为 1–6；布尔、非整数或越界值返回 400。

```json
{"ok":true,"text":"首选答案","candidates":["首选答案","其他候选"],"default":"引擎读数","beta":"引擎读数","length":5}
```

`text` 等于 `candidates[0]`；`default` / `beta` 仅供诊断。调用方核对回显 `length`，避免连接到忽略位数参数的旧服务。

`GET /` 返回 `{"ok":true,"service":"exmail-captcha-ocr"}`。支持 GET、POST、OPTIONS 的 CORS。

错误体为 `{"ok":false,"error":"..."}`：参数或图片无效为 400，请求体超过 2 MB 为 413，识别异常为 500。油猴调用使用 `GM_xmlhttpRequest` 并设置有限超时。

## 调用方处理

- 4 字符路径还原大小写；首选不一定正确，调用方遵循目标系统的失败与重试规则，不反复提交同一个答案。
- 其他长度通过 {image,length:5} 等参数指定，优先取符合长度与字符集要求的答案。是否重试、何时换图由目标系统决定；服务不执行登录或提交。

候选准确率取决于图片字体、大小写、干扰与样本，新增样式需用自己的人工标注和回归评估。
