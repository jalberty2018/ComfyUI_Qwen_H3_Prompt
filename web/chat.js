import { app } from "../../scripts/app.js";

function newSession() {
    return Array.from(crypto.getRandomValues(new Uint32Array(4)), n => n.toString(16).padStart(8, "0")).join("");
}

app.registerExtension({
    name: "QwenH3Prompt.Chat",
    async beforeRegisterNodeDef(nodeType, nodeData) {
        if (nodeData.name !== "QwenH3Chat") return;
        const created = nodeType.prototype.onNodeCreated;
        nodeType.prototype.onNodeCreated = function (...args) {
            created?.apply(this, args);
            const session = this.widgets.find(w => w.name === "session_id");
            let id = newSession();
            session.serializeValue = () => id;
            session.type = "hidden";
            session.computeSize = () => [0, -4];
            session.element?.style.setProperty("display", "none");
            const answer = document.createElement("textarea");
            answer.readOnly = true;
            answer.placeholder = "Answer";
            answer.style.cssText = "width:100%;height:100%;box-sizing:border-box;";
            this.addDOMWidget("answer_preview", "textarea", answer, { serialize: false });
            this.addWidget("button", "New conversation", null, () => {
                id = newSession();
                answer.value = "";
            });
            const executed = this.onExecuted;
            this.onExecuted = function (message) {
                executed?.call(this, message);
                if (message.session_id?.[0] === id) answer.value = message.answer[0];
            };
        };
    },
});
