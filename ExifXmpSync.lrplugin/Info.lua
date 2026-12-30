return {
    LrSdkVersion = 11.0,
    LrSdkMinimumVersion = 6.0,
    LrToolkitIdentifier = 'com.local.exifxmp.sync',
    LrPluginName = 'Exif XMP Direct Sync',
    LrInitPlugin = 'SyncInit.lua',
    LrForceInitPlugin = true,
    LrLibraryMenuItems = {
        {
            title = 'Apply Pending XMP Settings Now',
            file = 'ApplyNow.lua',
        },
    },
    VERSION = { major = 1, minor = 0, revision = 0 },
}
