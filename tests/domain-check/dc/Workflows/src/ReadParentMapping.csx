using System.Collections.Generic;
using System.Threading.Tasks;
using BBT.Workflow.Scripting;
using BBT.Workflow.Definitions;

// fixture (check 24): a blank credential and a hand-written act_sub forward on an instance task
public class ReadParentMapping : ScriptBase, IMapping
{
    public Task<ScriptResponse> InputHandler(WorkflowTask task, ScriptContext context)
    {
        var t = (GetInstanceTask)task;
        t.SetHeaders(new Dictionary<string, string?>
        {
            ["sub"] = "",
            ["act_sub"] = GetPropertyValue<string>(context.Headers, "act_sub", null)
        });
        return Task.FromResult(new ScriptResponse());
    }

    public Task<ScriptResponse> OutputHandler(ScriptContext context) =>
        Task.FromResult(new ScriptResponse { Data = context.Body });
}
