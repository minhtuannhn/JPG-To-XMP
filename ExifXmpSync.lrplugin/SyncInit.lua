local LrTasks = import 'LrTasks'
local LrFileUtils = import 'LrFileUtils'
local LrPathUtils = import 'LrPathUtils'

local ApplyCore = dofile(LrPathUtils.child(_PLUGIN.path, 'ApplyCore.lua'))

ApplyCore.log('SyncInit started')

LrTasks.startAsyncTask(function()
    local pendingPath = ApplyCore.getPendingPath()
    while true do
        if LrFileUtils.exists(pendingPath) then
            local ok, err = LrTasks.pcall(ApplyCore.applyPending, false)
            if not ok then
                ApplyCore.log('Loop error: ' .. tostring(err))
            end
        end
        LrTasks.sleep(0.5)
    end
end)
