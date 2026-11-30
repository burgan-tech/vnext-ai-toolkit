using System;
using System.Threading.Tasks;
using BBT.Workflow.Scripting;
using BBT.Workflow.Definitions;

// fixture (check 24): a file sent as base64 in an HTTP body — use AddMultipartFile on 0.0.107
public class UploadScanMapping : ScriptBase, IMapping
{
    public Task<ScriptResponse> InputHandler(WorkflowTask task, ScriptContext context)
    {
        var http = (HttpTask)task;
        var bytes = new byte[] { 1, 2, 3 };
        http.SetBody(new { file = Convert.ToBase64String(bytes) });
        return Task.FromResult(new ScriptResponse());
    }

    public Task<ScriptResponse> OutputHandler(ScriptContext context) =>
        Task.FromResult(new ScriptResponse { Data = context.Body });
}
