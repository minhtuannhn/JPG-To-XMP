local LrApplication = import 'LrApplication'
local LrApplicationView = import 'LrApplicationView'
local LrDevelopController = import 'LrDevelopController'
local LrDialogs = import 'LrDialogs'
local LrFileUtils = import 'LrFileUtils'
local LrPathUtils = import 'LrPathUtils'
local LrTasks = import 'LrTasks'

local ApplyCore = {}

function ApplyCore.getPendingPath()
    return LrPathUtils.child(_PLUGIN.path, 'pending_apply.lua')
end

function ApplyCore.log(msg)
    local logPath = LrPathUtils.child(_PLUGIN.path, 'sync_status.log')
    local f = io.open(logPath, 'a')
    if f then
        f:write(os.date('%Y-%m-%d %H:%M:%S') .. ' | ' .. tostring(msg) .. '\n')
        f:close()
    end
end

function ApplyCore.applyPending(manualTrigger)
    local pendingPath = ApplyCore.getPendingPath()
    if not LrFileUtils.exists(pendingPath) then
        if manualTrigger then
            LrDialogs.message('Exif XMP Direct Sync', 'Không có thông số XMP nào đang chờ áp dụng.', 'info')
        end
        return false
    end

    local catalog = LrApplication.activeCatalog()
    if not catalog then
        return false
    end
    local photo = catalog:getTargetPhoto()
    if not photo then
        if manualTrigger then
            LrDialogs.message('Exif XMP Direct Sync', 'Chưa có ảnh nào đang được chọn/mở trong Lightroom.', 'warning')
        end
        return false
    end

    local chunk, loadErr = loadfile(pendingPath)
    if not chunk then
        LrTasks.pcall(LrFileUtils.delete, pendingPath)
        ApplyCore.log('ERROR loadfile: ' .. tostring(loadErr))
        if manualTrigger then
            LrDialogs.message('Exif XMP Direct Sync', 'Lỗi đọc file thông số: ' .. tostring(loadErr), 'critical')
        end
        return false
    end

    local ok, data = LrTasks.pcall(chunk)
    if not ok or type(data) ~= 'table' or type(data.settings) ~= 'table' then
        LrTasks.pcall(LrFileUtils.delete, pendingPath)
        ApplyCore.log('ERROR invalid data table')
        if manualTrigger then
            LrDialogs.message('Exif XMP Direct Sync', 'Dữ liệu XMP không hợp lệ.', 'critical')
        end
        return false
    end

    LrTasks.pcall(LrFileUtils.delete, pendingPath)

    local presetName = data.name or 'ExifXmpSync'
    local writeOk, writeErr = LrTasks.pcall(function()
        catalog:withWriteAccessDo('Apply Exif XMP Settings', function()
            local preset = LrApplication.addDevelopPresetForPlugin(_PLUGIN, presetName, data.settings)
            photo:applyDevelopPreset(preset, _PLUGIN)
        end)
    end)

    if not writeOk then
        ApplyCore.log('ERROR applyDevelopPreset: ' .. tostring(writeErr))
        if manualTrigger then
            LrDialogs.message('Exif XMP Direct Sync', 'Lỗi áp dụng thông số: ' .. tostring(writeErr), 'critical')
        end
        return false
    end

    -- Khi Lightroom đang ở tab Develop, cập nhật trực tiếp các thanh kéo qua LrDevelopController
    local currentModule = nil
    pcall(function()
        currentModule = LrApplicationView.getCurrentModuleName()
    end)
    if currentModule == 'develop' then
        local devCount = 0
        for k, v in pairs(data.settings) do
            local setOk = LrTasks.pcall(LrDevelopController.setValue, k, v)
            if setOk then
                devCount = devCount + 1
            end
        end
        ApplyCore.log('APPLIED (develop live=' .. tostring(devCount) .. '): ' .. presetName)
    else
        ApplyCore.log('APPLIED (module=' .. tostring(currentModule) .. '): ' .. presetName)
    end

    LrDialogs.showBezel('Đã áp dụng XMP: ' .. presetName)
    return true
end

return ApplyCore
