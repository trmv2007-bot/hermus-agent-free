package com.rover.companion.accessibility

import android.accessibilityservice.AccessibilityService
import android.view.accessibility.AccessibilityEvent

/**
 * The accessibility bridge per Rover's consent model. This service only becomes
 * active when the user explicitly enables it in Settings > Accessibility (a system
 * consent surface). It presents the current window's hierarchy to DeviceController
 * so Rover can observe the semantic UI (text, labels, buttons, bounds, state).
 */
class RoverAccessibilityService : AccessibilityService() {
    companion object {
        @Volatile var instance: RoverAccessibilityService? = null
    }

    override fun onServiceConnected() {
        super.onServiceConnected()
        instance = this
    }

    override fun onAccessibilityEvent(event: AccessibilityEvent?) { /* app-driven queries */ }

    override fun onInterrupt() {}
}
