using System.Threading.Tasks;
using BBT.Workflow.Scripting;

// fixture (check 24): anonymous Headers on a SubFlow start fails with Instance:100023 on 0.0.107
public class ChildStartMapping : ScriptBase, ISubFlowMapping
{
    public Task<ScriptResponse> InputHandler(ScriptContext context) =>
        Task.FromResult(new ScriptResponse { Data = context.Instance.Data, Headers = new { sub = "svc" } });

    public Task<ScriptResponse> OutputHandler(ScriptContext context) =>
        Task.FromResult(new ScriptResponse { Data = context.Body });
}
