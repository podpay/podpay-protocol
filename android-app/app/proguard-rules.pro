# ProGuard rules for PODPAY Android App
-keepclassmembers class id.podpay.app.MainActivity$PodpayBridge {
    @android.webkit.JavascriptInterface <methods>;
}
