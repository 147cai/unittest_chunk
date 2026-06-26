package com.macro.mall.portal.service.impl;

import org.junit.jupiter.api.Test;
import org.junit.jupiter.api.extension.ExtendWith;
import org.mockito.Mock;
import org.mockito.junit.jupiter.MockitoExtension;
import org.mockito.Mockito;
import java.util.Arrays;
import java.util.Collections;
import java.util.List;
import org.junit.Assert;

import static org.junit.jupiter.api.Assertions.*;

@ExtendWith(MockitoExtension.class)
public class OmsPortalOrderServiceImplTest {

    @Mock
    private UmsMemberService memberService;

    @Mock
    private OmsCartItemService cartItemService;

    @Mock
    private UmsMemberReceiveAddressService memberReceiveAddressService;

    @Mock
    private UmsMemberCouponService memberCouponService;

    @Mock
    private UmsIntegrationConsumeSettingMapper integrationConsumeSettingMapper;

    @Test
    public void testGenerateConfirmOrder_normal() {
        // Arrange
        List<Long> cartIds = Arrays.asList(1L, 2L);
        UmsMember currentMember = new UmsMember();
        currentMember.setId(100L);
        currentMember.setIntegration(5000);
        
        List<CartPromotionItem> cartPromotionItemList = Arrays.asList(new CartPromotionItem(), new CartPromotionItem());
        List<UmsMemberReceiveAddress> addressList = Arrays.asList(new UmsMemberReceiveAddress());
        List<SmsCouponHistoryDetail> couponList = Arrays.asList(new SmsCouponHistoryDetail());
        UmsIntegrationConsumeSetting setting = new UmsIntegrationConsumeSetting();
        setting.setId(1L);
        
        ConfirmOrderResult.CalcAmount calcAmount = new ConfirmOrderResult.CalcAmount();
        
        Mockito.when(memberService.getCurrentMember()).thenReturn(currentMember);
        Mockito.when(cartItemService.listPromotion(100L, cartIds)).thenReturn(cartPromotionItemList);
        Mockito.when(memberReceiveAddressService.list()).thenReturn(addressList);
        Mockito.when(memberCouponService.listCart(cartPromotionItemList, 1)).thenReturn(couponList);
        Mockito.when(integrationConsumeSettingMapper.selectByPrimaryKey(1L)).thenReturn(setting);
        Mockito.doReturn(calcAmount).when(sut).calcCartAmount(cartPromotionItemList);
        
        // Act
        ConfirmOrderResult result = sut.generateConfirmOrder(cartIds);
        
        // Assert
        assertNotNull(result);
        assertEquals(cartPromotionItemList, result.getCartPromotionItemList());
        assertEquals(addressList, result.getMemberReceiveAddressList());
        assertEquals(couponList, result.getCouponHistoryDetailList());
        assertEquals(5000, result.getMemberIntegration());
        assertEquals(setting, result.getIntegrationConsumeSetting());
        assertEquals(calcAmount, result.getCalcAmount());
    }

    @Test
    public void testGenerateConfirmOrder_emptyCartIds() {
        // Arrange
        List<Long> cartIds = Collections.emptyList();
        UmsMember currentMember = new UmsMember();
        currentMember.setId(100L);
        currentMember.setIntegration(3000);
        
        List<CartPromotionItem> cartPromotionItemList = Collections.emptyList();
        List<UmsMemberReceiveAddress> addressList = Arrays.asList(new UmsMemberReceiveAddress());
        List<SmsCouponHistoryDetail> couponList = Collections.emptyList();
        UmsIntegrationConsumeSetting setting = new UmsIntegrationConsumeSetting();
        setting.setId(1L);
        
        ConfirmOrderResult.CalcAmount calcAmount = new ConfirmOrderResult.CalcAmount();
        
        Mockito.when(memberService.getCurrentMember()).thenReturn(currentMember);
        Mockito.when(cartItemService.listPromotion(100L, cartIds)).thenReturn(cartPromotionItemList);
        Mockito.when(memberReceiveAddressService.list()).thenReturn(addressList);
        Mockito.when(memberCouponService.listCart(cartPromotionItemList, 1)).thenReturn(couponList);
        Mockito.when(integrationConsumeSettingMapper.selectByPrimaryKey(1L)).thenReturn(setting);
        Mockito.doReturn(calcAmount).when(sut).calcCartAmount(cartPromotionItemList);
        
        // Act
        ConfirmOrderResult result = sut.generateConfirmOrder(cartIds);
        
        // Assert
        assertNotNull(result);
        assertTrue(result.getCartPromotionItemList().isEmpty());
        assertFalse(result.getMemberReceiveAddressList().isEmpty());
        assertTrue(result.getCouponHistoryDetailList().isEmpty());
        assertEquals(3000, result.getMemberIntegration());
        assertNotNull(result.getIntegrationConsumeSetting());
        assertNotNull(result.getCalcAmount());
    }

    @Test
    public void testGenerateConfirmOrder_nullCartIds() {
        // Arrange & Act + Assert
        NullPointerException exception = assertThrows(NullPointerException.class, () -> {
            sut.generateConfirmOrder(null);
        });
        assertTrue(exception.getMessage().contains("cartIds"));
    }

    @Test
    public void testGenerateConfirmOrder_memberNull() {
        // Arrange
        List<Long> cartIds = Arrays.asList(1L);
        Mockito.when(memberService.getCurrentMember()).thenReturn(null);
        
        // Act + Assert
        IllegalStateException exception = assertThrows(IllegalStateException.class, () -> {
            sut.generateConfirmOrder(cartIds);
        });
        assertTrue(exception.getMessage().contains("登录用户信息为空"));
    }

    @Test
    public void testGenerateConfirmOrder_integrationSettingNotFound() {
        // Arrange
        List<Long> cartIds = Arrays.asList(1L);
        UmsMember currentMember = new UmsMember();
        currentMember.setId(100L);
        currentMember.setIntegration(2000);
        
        List<CartPromotionItem> cartPromotionItemList = Collections.singletonList(new CartPromotionItem());
        List<UmsMemberReceiveAddress> addressList = Collections.emptyList();
        List<SmsCouponHistoryDetail> couponList = Collections.emptyList();
        
        ConfirmOrderResult.CalcAmount calcAmount = new ConfirmOrderResult.CalcAmount();
        
        Mockito.when(memberService.getCurrentMember()).thenReturn(currentMember);
        Mockito.when(cartItemService.listPromotion(100L, cartIds)).thenReturn(cartPromotionItemList);
        Mockito.when(memberReceiveAddressService.list()).thenReturn(addressList);
        Mockito.when(memberCouponService.listCart(cartPromotionItemList, 1)).thenReturn(couponList);
        Mockito.when(integrationConsumeSettingMapper.selectByPrimaryKey(1L)).thenReturn(null); // not found
        Mockito.doReturn(calcAmount).when(sut).calcCartAmount(cartPromotionItemList);
        
        // Act
        ConfirmOrderResult result = sut.generateConfirmOrder(cartIds);
        
        // Assert
        assertNotNull(result);
        assertNull(result.getIntegrationConsumeSetting()); // expected null-safe
        assertNotNull(result.getCalcAmount());
    }

}
