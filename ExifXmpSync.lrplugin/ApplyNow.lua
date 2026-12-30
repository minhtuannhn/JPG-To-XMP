local LrTasks = import 'LrTasks'
local LrPathUtils = import 'LrPathUtils'

local ApplyCore = dofile(LrPathUtils.child(_PLUGIN.path, 'ApplyCore.lua'))

LrTasks.startAsyncTask(function()
    ApplyCore.applyPending(true)
end)
